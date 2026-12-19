import asyncio
import ipaddress
import json
import os
import re
import socket
import unicodedata
from collections.abc import AsyncIterator, Iterable, Iterator
from contextlib import asynccontextmanager
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from urllib.parse import SplitResult, parse_qsl, urljoin, urlsplit

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from accounts import CurrentUser
from company_interviews import resolve_employer


router = APIRouter(prefix='/api/vacancy-prep')
MAX_URL_LENGTH = 2048
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 3
TOTAL_TIMEOUT = 8
MAX_TITLE_LENGTH = 160
MAX_TEXT_LENGTH = 16_000
HTML_TYPES = ('text/html', 'application/xhtml+xml')
HOST_LABEL = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')
LOCAL_SUFFIXES = ('.localhost', '.local', '.internal', '.home.arpa', '.test', '.invalid', '.example', '.onion')
GLOBAL_UNICAST_V6 = ipaddress.IPv6Network('2000::/3')
# Older Python releases can classify parts of these special-purpose ranges as global.
SPECIAL_PURPOSE_V4 = (ipaddress.IPv4Network('192.0.0.0/24'), ipaddress.IPv4Network('192.88.99.0/24'))
INVALID_URL = 'Укажи корректную HTTPS-ссылку на публичную вакансию.'
FALLBACK = 'Вставь текст вакансии вручную.'


class VacancyUrlInput(BaseModel):
    url: str


class ImportedVacancy(BaseModel):
    title: str
    text: str
    truncated: bool
    employer: str | None = None


class ImportFailed(Exception):
    pass


def _check_url_characters(url: str) -> None:
    if not url or len(url) > MAX_URL_LENGTH or any(
        char == '\\' or char.isspace() or unicodedata.category(char).startswith('C') for char in url
    ):
        raise ImportFailed(INVALID_URL)


def _public_url(value: str) -> SplitResult:
    _check_url_characters(value)
    try:
        parsed = urlsplit(value)
        authority = re.fullmatch(r'([^:@\[\]]+)(?::443)?', parsed.netloc)
        if parsed.scheme != 'https' or not authority:
            raise ImportFailed(INVALID_URL)
        hostname = authority[1].encode('idna').decode('ascii').lower().removesuffix('.')
    except ValueError as exc:
        raise ImportFailed(INVALID_URL) from exc

    labels = hostname.split('.')
    if (len(hostname) > 253 or len(labels) < 2 or not labels[-1][:1].isalpha()
            or hostname.endswith(LOCAL_SUFFIXES) or not all(HOST_LABEL.fullmatch(label) for label in labels)):
        raise ImportFailed(INVALID_URL)
    return parsed._replace(netloc=hostname, fragment='')


def _public_ip(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if not address.is_global or address.is_multicast or address.is_reserved:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        # Restrict IPv6 to global unicast and exclude transition tunnels and scoped addresses.
        return (address in GLOBAL_UNICAST_V6 and address.sixtofour is None
                and address.teredo is None and address.scope_id is None)
    return not any(address in network for network in SPECIAL_PURPOSE_V4)


async def _resolve_public_ip(hostname: str) -> str:
    loop = asyncio.get_running_loop()
    # An absolute DNS name avoids resolver search suffixes.
    records = await loop.getaddrinfo(hostname + '.', 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    addresses = [ipaddress.ip_address(record[4][0]) for record in records]
    if not addresses or not all(_public_ip(address) for address in addresses):
        raise ImportFailed(INVALID_URL)
    return str(next((address for address in addresses if address.version == 4), addresses[0]))


@asynccontextmanager
async def _get(url: httpx.URL, *, headers: dict[str, str],
               hostname: str | None = None) -> AsyncIterator[httpx.Response]:
    extensions: dict[str, object] = {'timeout': httpx.Timeout(4).as_dict()}
    if hostname:
        # HTTPX connects to the numeric URL. HTTP Core uses sni_hostname for SNI and certificate verification.
        extensions['sni_hostname'] = hostname
        headers = {**headers, 'Host': hostname}
    request = httpx.Request('GET', url, headers={**headers, 'Accept-Encoding': 'identity'}, extensions=extensions)
    # A transport sends only this request, without client-level cookies or redirect processing.
    async with httpx.AsyncHTTPTransport(trust_env=False) as transport:
        response = await transport.handle_async_request(request)
        response.request = request
        try:
            yield response
        finally:
            await response.aclose()


async def _read_body(response: httpx.Response, content_types: tuple[str, ...]) -> bytes:
    response.raise_for_status()
    media_type = response.headers.get('content-type', '').partition(';')[0].strip().lower()
    if media_type not in content_types or response.headers.get('content-encoding', 'identity').lower() != 'identity':
        raise ImportFailed('Страница вернула неподдерживаемый формат.')
    declared_size = response.headers.get('content-length')
    if declared_size is not None and int(declared_size) > MAX_RESPONSE_BYTES:
        raise ImportFailed('Страница вакансии слишком большая.')
    body = bytearray()
    async for chunk in response.aiter_raw():
        if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
            raise ImportFailed('Страница вакансии слишком большая.')
        body.extend(chunk)
    return bytes(body)


class _PlainTextParser(HTMLParser):
    BLOCKS = frozenset('article blockquote br div h1 h2 h3 h4 h5 h6 hr ol p pre section table tr ul'.split())
    IGNORED = frozenset('head iframe noscript script style template'.split())

    def __init__(self, *, keep_headings: bool = False) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.ignored: list[str] = []
        self.keep_headings = keep_headings

    def handle_starttag(self, tag, attrs):
        if tag in self.IGNORED:
            self.ignored.append(tag)
        elif not self.ignored:
            if tag == 'li':
                self.parts.append('\n• ')
            elif self.keep_headings and tag in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6'):
                self.parts.append('\n' + '#' * int(tag[1]) + ' ')
            elif tag in self.BLOCKS:
                self.parts.append('\n')

    def handle_endtag(self, tag):
        if self.ignored:
            if tag == self.ignored[-1]:
                self.ignored.pop()
        elif tag in self.BLOCKS or tag == 'li':
            self.parts.append('\n')
        elif tag in ('td', 'th'):
            self.parts.append(' ')

    def handle_data(self, data):
        if not self.ignored:
            self.parts.append(data)


def _feed_html(parser: HTMLParser, value: str) -> None:
    try:
        parser.feed(value)
        parser.close()
    except AssertionError:
        # Older HTMLParser versions raise this on malformed declarations.
        raise ImportFailed('Страница содержит некорректный HTML.') from None


def _plain_text(value: str, *, keep_headings: bool = False) -> str:
    parser = _PlainTextParser(keep_headings=keep_headings)
    _feed_html(parser, value)
    # JSON can contain a lone surrogate, which cannot be encoded in the HTTP response.
    clean = ''.join(char for char in ''.join(parser.parts)
                    if char.isspace() or unicodedata.category(char) not in ('Cc', 'Cs'))
    lines = (' '.join(line.split()) for line in clean.splitlines())
    return '\n'.join(line for line in lines if line)


def _format_vacancy(title: object, description: object, skills: object, facts: Iterable[str] = (),
                    employer: object = None) -> ImportedVacancy | None:
    if not isinstance(title, str) or not isinstance(description, str):
        return None
    heading = ' '.join(_plain_text(title).split())
    description = _plain_text(description, keep_headings=True)
    if not heading or not description:
        return None

    items = skills if isinstance(skills, list) else [skills]
    skill_names = {}
    for item in items:
        name = item.get('name') if isinstance(item, dict) else item
        if isinstance(name, str):
            name = ' '.join(_plain_text(name).split())
            if name:
                skill_names.setdefault(name.casefold(), name)

    title = heading[:MAX_TITLE_LENGTH].rstrip()
    sections = [title]
    if skill_names:
        sections.append('Ключевые навыки\n' + '\n'.join(f'• {name}' for name in skill_names.values()))
    conditions = '\n'.join(f'• {cleaned}' for fact in facts if (cleaned := ' '.join(_plain_text(fact).split())))
    if conditions:
        sections.append('Условия\n' + conditions)
    sections.append(description)
    text = '\n\n'.join(sections)
    employer_name = _plain_text(employer).replace('\n', ' ')[:MAX_TITLE_LENGTH] if isinstance(employer, str) else ''
    employer_name = resolve_employer(employer_name or None, text, title)
    return ImportedVacancy(title=title, text=text[:MAX_TEXT_LENGTH].rstrip(), employer=employer_name,
                           truncated=len(heading) > MAX_TITLE_LENGTH or len(text) > MAX_TEXT_LENGTH)


class _JobPostingParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.scripts: list[str] = []
        self.capture = False

    def handle_starttag(self, tag, attrs):
        if tag == 'script':
            mime_type = dict(attrs).get('type') or ''
            self.capture = mime_type.strip().lower() == 'application/ld+json'

    def handle_endtag(self, tag):
        if tag == 'script':
            self.capture = False

    def handle_data(self, data):
        if self.capture:
            self.scripts.append(data)


class _HhDetailsParser(HTMLParser):
    FIELD_LABELS = {
        'work-experience-text': 'Опыт работы',
        'common-employment-text': 'Тип занятости',
        'vacancy-hiring-formats': 'Оформление',
        'work-schedule-by-days-text': 'График',
        'working-hours-text': 'Рабочие часы',
        'work-formats-text': 'Формат работы',
    }

    def __init__(self) -> None:
        super().__init__()
        self.archived = False
        self.skills: list[str] = []
        self.facts: dict[str, str] = {}
        self.tag: str | None = None
        self.field = ''
        self.depth = 0
        self.parts: list[str] = []
        self.ignored: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in _PlainTextParser.IGNORED:
            self.ignored.append(tag)
        if self.ignored:
            return
        field = dict(attrs).get('data-qa') or ''
        if field == 'vacancy-title-archived-text':
            self.archived = True
        if self.tag:
            self.depth += int(self.tag == tag)
            return
        if field == 'skills-element' or field in self.FIELD_LABELS:
            self.tag, self.field, self.depth = tag, field, 1
            self.parts = []

    def handle_endtag(self, tag):
        if self.ignored:
            if tag == self.ignored[-1]:
                self.ignored.pop()
            return
        if tag != self.tag:
            return
        self.depth -= 1
        if self.depth:
            return
        text = ' '.join(' '.join(self.parts).split())
        if text and self.field == 'skills-element':
            self.skills.append(text)
        elif text and (label := self.FIELD_LABELS.get(self.field)):
            value = text.removeprefix(label).lstrip(' :')
            if value:
                self.facts.setdefault(self.field, f'{label}: {value}')
        self.tag = None

    def handle_data(self, data):
        if self.tag and not self.ignored and data.strip():
            self.parts.append(data)


def _graph_nodes(document: object) -> Iterator[dict]:
    pending = [document]
    while pending:
        node = pending.pop()
        if isinstance(node, list):
            pending.extend(reversed(node))
        elif isinstance(node, dict):
            yield node
            if '@graph' in node:
                pending.append(node['@graph'])


def _schema_type(node: dict, name: str) -> bool:
    value = node.get('@type')
    return any(kind in (name, f'https://schema.org/{name}', f'http://schema.org/{name}')
               for kind in (value if isinstance(value, list) else [value]))


def _address(value: object, url: str) -> str | None:
    if isinstance(value, dict):
        value = value.get('@id')
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return urljoin(url, value.strip())
    except ValueError:
        return None


def _page_key(value: str) -> tuple | None:
    try:
        address = urlsplit(value)
        hostname = address.hostname
        if not hostname:
            return None
        if hostname.endswith('.hh.ru'):
            hostname = 'hh.ru'
        query = () if hostname == 'hh.ru' and re.fullmatch(r'/vacancy/\d+/?', address.path) else tuple(sorted(
            (key, val) for key, val in parse_qsl(address.query)
            if not key.lower().startswith('utm_') and key.lower() != 'hhtmfrom'
        ))
        return hostname, address.port, address.path.rstrip('/') or '/', query
    except ValueError:
        return None


def _select_posting(nodes: list[dict], url: str) -> dict | None:
    postings = [node for node in nodes if _schema_type(node, 'JobPosting')]
    page_key = _page_key(url)
    def entity_key(address: str) -> tuple:
        return _page_key(address), urlsplit(address).fragment

    identified: dict[tuple, dict] = {}
    for node in postings:
        if identity := _address(node.get('@id'), url):
            identified.setdefault(entity_key(identity), node)

    def unique(candidates: list[dict]) -> list[dict]:
        return list({json.dumps(node, sort_keys=True): node for node in candidates}.values())

    direct = unique([node for node in postings
                     if (address := _address(node.get('url'), url)) and _page_key(address) == page_key])
    if len(direct) == 1:
        return direct[0]

    main = []
    for node in nodes:
        if not _schema_type(node, 'WebPage') or not node.get('mainEntity'):
            continue
        address = _address(node.get('url') or node.get('@id'), url)
        if address and _page_key(address) != page_key:
            continue
        entities = node['mainEntity'] if isinstance(node['mainEntity'], list) else [node['mainEntity']]
        for entity in entities:
            if isinstance(entity, dict) and _schema_type(entity, 'JobPosting') and ('title' in entity or 'description' in entity):
                main.append(entity)
            elif (identity := _address(entity, url)) and entity_key(identity) in identified:
                main.append(identified[entity_key(identity)])
    main = unique(main)
    if len(main) == 1 and (not direct or main[0] in direct):
        return main[0]
    if not direct and not main and len(postings) == 1:
        address = _address(postings[0].get('url') or postings[0].get('@id'), url)
        if not address or _page_key(address) == page_key:
            return postings[0]
    return None


def _salary_number(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)) or len(str(value)) > 24:
        return None
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    if not amount.is_finite() or not 0 <= amount < 10**13:
        return None
    number = f'{amount:,.2f}'.rstrip('0').rstrip('.')
    return number.replace(',', ' ').replace('.', ',')


def _salary_fact(low, high, currency, period=None, gross=None) -> str | None:
    low, high = _salary_number(low), _salary_number(high)
    if low is None and high is None:
        return None
    if low is not None and high is not None:
        amount = low if low == high else f'{low}–{high}'
    else:
        amount = f'от {low}' if low is not None else f'до {high}'
    if isinstance(currency, str) and re.fullmatch(r'[A-Za-z]{3}', currency):
        code = currency.upper()
        amount += ' ' + ('₽' if code in ('RUR', 'RUB') else code)
    if isinstance(period, dict):
        period = period.get('id') or period.get('name')
    if isinstance(period, str):
        unit = {'hour': 'в час', 'day': 'в день', 'week': 'в неделю', 'month': 'в месяц', 'year': 'в год'}
        period = unit.get(period.casefold(), period.strip()[:80])
        if period:
            amount += f', {period}'
    if type(gross) is bool:
        amount += ', до вычета налогов' if gross else ', на руки'
    return f'Оплата: {amount}'


def _job_salary(posting: dict) -> str | None:
    salary = posting.get('baseSalary')
    if not isinstance(salary, dict):
        return None
    value = salary.get('value')
    if not isinstance(value, dict):
        return _salary_fact(value, value, salary.get('currency'), salary.get('unitText'))
    single = value.get('value')
    return _salary_fact(value.get('minValue', single), value.get('maxValue', single),
                        salary.get('currency'), value.get('unitText') or salary.get('unitText'))


def _extract_job_posting(html: str, *, url: str, hh: bool = False) -> ImportedVacancy | None:
    parser = _JobPostingParser()
    _feed_html(parser, html)
    page_details = _HhDetailsParser()
    if hh:
        _feed_html(page_details, html)
    nodes = []
    for script in parser.scripts:
        try:
            document = json.loads(script.strip().lstrip('\ufeff'))
        except (ValueError, RecursionError):
            continue
        nodes.extend(_graph_nodes(document))
    posting = _select_posting(nodes, url)
    if posting is not None:
        facts = list(page_details.facts.values())
        if salary := _job_salary(posting):
            facts.append(salary)
        organization = posting.get('hiringOrganization')
        vacancy = _format_vacancy(posting.get('title'), posting.get('description'),
                                  page_details.skills or posting.get('skills'), facts,
                                  employer=organization.get('name') if isinstance(organization, dict) else organization)
        if vacancy is not None:
            return vacancy
    if page_details.archived:
        raise ImportFailed('Вакансия на HH в архиве, описание скрыто.')
    return None


def _hh_api_facts(data: dict) -> Iterator[str]:
    enriched = data.get('salary_range')
    standard = data.get('salary')
    salary = dict(standard) if isinstance(standard, dict) else {}
    if isinstance(enriched, dict):
        salary.update({key: value for key, value in enriched.items() if value is not None})
    period = salary.get('period') or salary.get('mode')
    if fact := _salary_fact(salary.get('from'), salary.get('to'), salary.get('currency'), period, salary.get('gross')):
        yield fact
    fields = {
        'area': 'Город',
        'experience': 'Опыт работы',
        'employment': 'Тип занятости',
        'employment_form': 'Тип занятости',
        'employment_forms': 'Оформление',
        'work_schedule_by_days': 'График',
        'working_hours': 'Рабочие часы',
        'work_format': 'Формат работы',
    }
    if data.get('employment_form'):
        fields.pop('employment')
    for field, label in fields.items():
        value = data.get(field)
        items = value if isinstance(value, list) else [value]
        names = [item['name'] for item in items if isinstance(item, dict) and isinstance(item.get('name'), str)]
        if names:
            yield f'{label}: ' + ', '.join(names)


async def _load_hh(path: str) -> ImportedVacancy | None:
    match = re.fullmatch(r'/vacancy/([0-9]+)/?', path)
    if not match:
        raise ImportFailed('Укажи ссылку на конкретную вакансию HeadHunter.')
    user_agent = os.getenv('HH_USER_AGENT', 'easy-sobes/0.1')
    upstream = httpx.URL(f'https://api.hh.ru/vacancies/{match[1]}')
    headers = {'Accept': 'application/json', 'HH-User-Agent': user_agent, 'User-Agent': user_agent}
    async with _get(upstream, headers=headers) as response:
        body = await _read_body(response, ('application/json',))
    data = json.loads(body)
    if not isinstance(data, dict):
        return None
    employer = data.get('employer')
    return _format_vacancy(data.get('name'), data.get('description'), data.get('key_skills'), _hh_api_facts(data),
                           employer=employer.get('name') if isinstance(employer, dict) else None)


def _redirect_url(url: SplitResult, location: str) -> str:
    _check_url_characters(location)
    parsed = urlsplit(location)
    if (parsed.scheme or location.startswith('//')) and not parsed.netloc:
        raise ImportFailed(INVALID_URL)
    return urljoin(url.geturl(), location)


async def _load_vacancy(value: str) -> ImportedVacancy | None:
    tried_hh_api = False
    for hop in range(MAX_REDIRECTS + 1):
        url = _public_url(value)
        hostname = url.netloc
        if not tried_hh_api and (hostname == 'hh.ru' or hostname.endswith('.hh.ru')):
            tried_hh_api = True
            try:
                vacancy = await _load_hh(url.path)
            except httpx.HTTPStatusError as failure:
                if failure.response.status_code not in (401, 403, 404):
                    raise
            else:
                if vacancy is not None:
                    return vacancy

        address = await _resolve_public_ip(hostname)
        pinned = httpx.URL(url.geturl()).copy_with(host=address)
        headers = {'Accept': ', '.join(HTML_TYPES), 'User-Agent': 'easy-sobes/0.1'}
        async with _get(pinned, headers=headers, hostname=hostname) as response:
            if response.has_redirect_location:
                if hop == MAX_REDIRECTS:
                    raise ImportFailed('Ссылка перенаправляет слишком много раз.')
                value = _redirect_url(url, response.headers['location'])
                continue
            body = await _read_body(response, HTML_TYPES)
            encoding = response.encoding or 'utf-8'
        return await asyncio.to_thread(_extract_job_posting, body.decode(encoding, errors='replace'), url=url.geturl(),
                                       hh=hostname == 'hh.ru' or hostname.endswith('.hh.ru'))
    return None


@router.post('/import-url', response_model_exclude_none=True)
async def import_vacancy_url(data: VacancyUrlInput, user: CurrentUser) -> ImportedVacancy:
    try:
        async with asyncio.timeout(TOTAL_TIMEOUT):
            vacancy = await _load_vacancy(data.url.strip(' '))
        if vacancy is not None:
            return vacancy
        raise ImportFailed('Не удалось найти название и описание вакансии на странице.')
    except ImportFailed as exc:
        raise HTTPException(422, f'{exc} {FALLBACK}') from None
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError, LookupError, RecursionError):
        raise HTTPException(422, f'Не удалось загрузить вакансию по ссылке. {FALLBACK}') from None
