"""Импорт PDF и резюме через официальный API HeadHunter."""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
from io import BytesIO
from pathlib import PurePath
from typing import Annotated, Literal
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from pypdf import PdfReader
from pypdf.errors import PdfReadError
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException

from accounts import CurrentUser, Db
from models import now_ms
from resume_store import ResumeDraft, create_record, resume_view

router = APIRouter(prefix='/api/resumes')
MAX_PDF_BYTES = 10 * 1024 * 1024
MAX_PDF_PAGES = 30
HH_COOKIE = 'easy_sobes_hh'
HH_CALLBACK = '/api/resumes/hh/callback'
HH_TIMEOUT = 600
HH_API = 'https://api.hh.ru'
HH_ID = re.compile(r'[a-zA-Z0-9_-]{8,100}')
HEADING = re.compile(
    r'^(желаемая должность(?: и зарплата)?|опыт работы|experience|work experience|'
    r'образование|education|ключевые навыки|технические навыки|навыки(?: и инструменты)?|'
    r'skills(?:\s*&\s*technical tools)?|technical skills|technical tools|знание языков|языки|languages|'
    r'(?:(?:academic|personal|relevant|selected|technical) )?projects|project experience|'
    r'(?:(?:избранные|личные|учебные|технические) )?проекты|пет-проекты|проектный опыт|'
    r'дополнительная информация|о себе|summary|about me)(?=$|\s*[:—–])\s*[:—–]?\s*(.*)$',
    re.I,
)
EMAIL = re.compile(r'\b[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}\b', re.I)
PHONE = re.compile(r'(?<!\d)(?:\+\d[ \d()\-]{8,20}\d|8[ \d()\-]{9,18}\d)(?!\d)')
LINK = re.compile(r'https?://[^\s<>]+', re.I)
BULLET = re.compile(r'^(?:[•●▪◦‣·*–—-]|\d{1,2}[.)])\s+')
PERIOD = re.compile(
    r'^((?:\d{2}\.\d{4}|\d{4}-\d{2}(?:-\d{2})?|[а-яa-z]+\s+\d{4}|\d{4}))\s*(?:[—–]|\s-\s)\s*'
    r'((?:\d{2}\.\d{4}|\d{4}-\d{2}(?:-\d{2})?|[а-яa-z]+\s+\d{4}|\d{4}|(?:по\s+)?настоящее время|present))',
    re.I,
)
MONTHS = dict(zip(
    'январ феврал март апрел ма июн июл август сентябр октябр ноябр декабр'.split(),
    range(1, 13),
))


def iso_date(value):
    if not isinstance(value, str):
        return ''
    value = value.strip().lower()
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        return value
    if re.fullmatch(r'\d{4}(?:-\d{2})?', value):
        return f'{value}-01' if len(value) > 4 else f'{value}-01-01'
    if match := re.fullmatch(r'(\d{2})\.(\d{4})', value):
        return f'{match[2]}-{match[1]}-01'
    if match := re.fullmatch(r'([а-я]+)\s+(\d{4})', value):
        month = next((num for prefix, num in MONTHS.items() if match[1].startswith(prefix)), None)
        if month:
            return f'{match[2]}-{month:02}-01'
    return ''


def tidy(value, size=400):
    return value.replace('\x00', '').strip()[:size] if isinstance(value, str) else ''


def nonempty_fields(text):
    return [tidy(line, 30_000) for line in text.splitlines() if tidy(line)]


def pdf_date(value):
    if match := re.fullmatch(r'([a-z]+)\s+(\d{4})', value, re.I):
        months = 'january february march april may june july august september october november december'.split()
        month = match[1].lower()
        if month == 'sept':
            month = 'sep'
        for number, name in enumerate(months, 1):
            if month in (name, name[:3]):
                return f'{match[2]}-{number:02}-01'
    return iso_date(value)


def group_by_dates(lines, *, inline_jobs=False):
    date = ('', '')
    block = []
    for line in lines:
        fields = [part.strip() for part in line.split('|', 3)] if inline_jobs else []
        inline_period = PERIOD.fullmatch(fields[2]) if len(fields) == 3 and all(fields[:2]) else None
        if found := inline_period or PERIOD.match(line):
            if block:
                yield date, block
            date = (pdf_date(found[1]), pdf_date(found[2]))
            block = fields[:2] if inline_period else []
        else:
            block.append(line)
    if block:
        yield date, block


def experience_points(lines):
    points = []
    marked = False
    for line in lines:
        if marker := BULLET.match(line):
            points.append(line[marker.end():])
            marked = True
        elif marked:
            points[-1] += ' ' + line
        else:
            points.append(line)
    return [tidy(point, 3000) for point in points[:80]]


def pdf_layout_risk(page):
    try:
        layout = page.extract_text(extraction_mode='layout', layout_mode_space_vertically=False)
    except Exception:
        # Эвристика не должна мешать импорту уже извлечённого текста.
        return False

    # Совпадающее начало правого блока на нескольких строках даёт признак колонок.
    # Даты и короткие подписи у правого края часто встречаются и в одной колонке.
    lines = layout.splitlines()
    width = max((len(line.rstrip()) for line in lines), default=0)
    right_starts = {}
    for line in lines:
        row = re.fullmatch(r' *(\S.*?) {6,}(\S.*)', line)
        if not row or re.search(r'\d', line):
            continue
        if not all(sum(char.isalpha() for char in part) >= 3 for part in row.groups()):
            continue
        start = row.start(2)
        if start >= width * 0.82:
            continue
        for position in range(start - 1, start + 2):
            right_starts[position] = right_starts.get(position, 0) + 1
            if right_starts[position] >= 3:
                return True
    return False


def pdf_document(name, pages, *, size_bytes=None, layout_risk=False):
    text = '\n'.join(pages)
    blocks = {'head': []}
    current = 'head'
    for line in nonempty_fields(text):
        heading = HEADING.match(line)
        if heading:
            label = heading[1].lower()
            value = heading[2]
            if current == 'skills' and label == 'languages' and value:
                blocks[current].append(value)
                continue
            if 'должность' in label:
                current = 'role'
            elif label in {'опыт работы', 'experience', 'work experience'}:
                current = 'experience'
            elif label in {'образование', 'education'}:
                current = 'education'
            elif 'навыки' in label or 'skills' in label or label == 'technical tools':
                current = 'skills'
            elif 'язык' in label or label == 'languages':
                current = 'languages'
            elif 'project' in label or 'проект' in label:
                current = 'summary'
                blocks.setdefault(current, []).append(line)
                continue
            else:
                current = 'summary'
            blocks.setdefault(current, [])
            if not value:
                continue
            if current in {'experience', 'education'} and not line[heading.end(1):].lstrip().startswith(':'):
                continue
            if current == 'experience' and re.fullmatch(
                r'(?:\d+\s+(?:years?|months?|года?|лет|месяц(?:а|ев)?)(?:[ ,]+|$))+', value, re.I,
            ):
                continue
            blocks[current].append(value)
        else:
            blocks[current].append(line)

    contacts_text = '\n'.join(blocks['head'])
    candidates = [
        line for line in blocks['head']
        if not (EMAIL.search(line) or PHONE.search(line) or LINK.search(line) or re.match(r'^резюме\b', line, re.I))
    ]
    name_line = tidy(candidates[0]) if candidates else ''
    role_lines = blocks.get('role', [])
    role = tidy(role_lines[0]) if role_lines else tidy(candidates[1]) if len(candidates) > 1 else ''
    email = EMAIL.search(contacts_text)
    phone = PHONE.search(contacts_text)
    links = list(dict.fromkeys(tidy(link.rstrip('.,;)')) for link in LINK.findall(contacts_text)))[:30]
    summary = '\n'.join((*candidates[1 if role_lines else 2:], *role_lines[1:], *blocks.get('summary', [])))
    experience = [
        {'company': tidy(lines[0]), 'title': tidy(lines[1]) if len(lines) > 1 else '', 'start': start, 'end': end,
         'bullets': experience_points(lines[2:])}
        for (start, end), lines in group_by_dates(blocks.get('experience', []), inline_jobs=True)
    ][:60]
    education = [
        {'school': tidy(group[0]), 'specialty': tidy(' · '.join(group[1:])), 'start': start, 'end': end}
        for (start, end), group in group_by_dates(blocks.get('education', []))
    ][:60]
    skill_lines = [re.sub(r'^(?:technologies|tools|инструменты|технологии)\s*:\s*', '', line, flags=re.I)
                   for line in blocks.get('skills', [])]
    skills = [
        tidy(skill) for line in skill_lines
        for skill in re.split(r'[,;·•]| {2,}', line) if skill.strip()
    ][:200]
    languages = []
    for line in blocks.get('languages', [])[:30]:
        pieces = re.split(r'\s*[—–:]\s*|\s+-\s+', line, maxsplit=1)
        languages.append({'name': tidy(pieces[0]), 'level': tidy(pieces[1]) if len(pieces) > 1 else ''})

    # Повторяющийся верхний или нижний текст учитывается только у многостраничного PDF.
    boundaries = [nonempty_fields(page) for page in pages]
    edges = [lines[:1] + lines[-1:] for lines in boundaries if lines]
    repeated = [tidy(line) for line in set(edges[0]) if all(line in page for page in edges[1:])] if len(edges) > 1 else []
    return ResumeDraft(
        name=tidy(PurePath(name).stem, 200) or 'Резюме из PDF', source='pdf',
        contacts={'name': name_line, 'role': role, 'email': email[0] if email else '',
                  'phone': phone[0] if phone else '', 'links': links},
        summary=tidy(summary, 30_000), experience=experience, education=education,
        skills=list(dict.fromkeys(skills)), languages=languages,
        file={
            'fileName': tidy(name, 255), 'pages': len(pages), 'headerFooterText': repeated,
            'textPages': sum(bool(page.strip()) for page in pages), 'sizeBytes': size_bytes,
            'layoutVerified': False, 'layoutRisk': True if layout_risk else None,
        },
    )


async def read_pdf(request: Request):
    if request.headers.get('content-type', '').partition(';')[0].strip().lower() != 'multipart/form-data':
        raise HTTPException(422, 'Выберите PDF-файл')
    size = 0

    async def receive():
        nonlocal size
        message = await request.receive()
        size += len(message.get('body', b''))
        if size > MAX_PDF_BYTES + 16 * 1024:
            raise HTTPException(413, 'PDF должен быть не больше 10 МБ')
        return message

    try:
        async with Request(request.scope, receive).form(max_files=1, max_fields=0) as form:
            file = form.get('file')
            if not isinstance(file, UploadFile):
                raise HTTPException(422, 'Выберите PDF-файл')
            raw = await file.read(MAX_PDF_BYTES + 1)
            name = PurePath((file.filename or 'Резюме.pdf').replace('\\', '/')).name
    except StarletteHTTPException as error:
        if error.status_code == 400:
            raise HTTPException(400, 'Не удалось прочитать загруженный файл') from error
        raise
    if len(raw) > MAX_PDF_BYTES:
        raise HTTPException(413, 'PDF должен быть не больше 10 МБ')
    return name, raw


@router.post('/pdf', status_code=201)
def upload_pdf(db: Db, user: CurrentUser, upload: Annotated[tuple[str, bytes], Depends(read_pdf)]):
    name, raw = upload
    if not raw.startswith(b'%PDF-'):
        raise HTTPException(415, 'Выберите PDF-файл')
    try:
        reader = PdfReader(BytesIO(raw))
        if reader.is_encrypted:
            raise HTTPException(422, 'Снимите пароль с PDF перед загрузкой')
        if not 0 < len(reader.pages) <= MAX_PDF_PAGES:
            raise HTTPException(422, 'Загрузите PDF с 1–30 страницами')
        pages = [page.extract_text() or '' for page in reader.pages]
    except (PdfReadError, ValueError, TypeError, RecursionError, NotImplementedError, IndexError):
        raise HTTPException(422, 'Не удалось прочитать PDF. Попробуйте сохранить его заново')
    if not any(page.strip() for page in pages):
        raise HTTPException(422, 'В PDF нет читаемого текста. Загрузите файл с текстовым слоем или заполните анкету')
    layout_risk = any(text.strip() and pdf_layout_risk(page) for page, text in zip(reader.pages, pages))
    draft = pdf_document(name, pages, size_bytes=len(raw), layout_risk=layout_risk)
    return resume_view(create_record(db, user, draft))


HHDestination = Literal['resume', 'vacancy']


class HHLink(BaseModel):
    url: str = Field(max_length=1000)
    destination: HHDestination = 'resume'


def hh_resume_id(value):
    try:
        url = urlsplit(value.strip())
    except ValueError:
        return None
    if url.scheme != 'https' or not (url.hostname == 'hh.ru' or (url.hostname or '').endswith('.hh.ru')):
        return None
    if url.username or url.password:
        return None
    match = re.fullmatch(r'/resume/([^/]+)/?', url.path)
    return match[1] if match and HH_ID.fullmatch(match[1]) else None


def hh_settings():
    return (
        os.getenv('HH_CLIENT_ID', '').strip(),
        os.getenv('HH_CLIENT_SECRET', '').strip(),
        os.getenv('HH_REDIRECT_URI', 'http://localhost:5173' + HH_CALLBACK).strip(),
    )


def sign_state(payload, secret):
    base = base64.urlsafe_b64encode(json.dumps(payload, separators=(',', ':')).encode()).decode().rstrip('=')
    signature = hmac.new(secret.encode(), base.encode(), hashlib.sha256).hexdigest()
    return f'{base}.{signature}'


def verify_state(cookie, state, owner, secret) -> tuple[str, HHDestination, int] | None:
    """Проверяет привязку state. Срок проверяется в callback перед импортом."""
    if not cookie or not state or not secret or len(cookie) > 1024:
        return None
    base, dot, signature = cookie.partition('.')
    expected = hmac.new(secret.encode(), base.encode(), hashlib.sha256).hexdigest()
    if not dot or not signature.isascii() or not hmac.compare_digest(signature, expected):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(base + '=' * (-len(base) % 4)))
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get('owner') != owner or data.get('nonce') != state:
        return None
    destination = data.get('destination', 'resume')
    resume_id = data.get('resume')
    expires = data.get('expires')
    if destination not in ('resume', 'vacancy') or type(expires) is not int:
        return None
    if not isinstance(resume_id, str) or not HH_ID.fullmatch(resume_id):
        return None
    return resume_id, destination, expires


@router.post('/hh/start')
def start_hh(data: HHLink, response: Response, user: CurrentUser):
    resume_id = hh_resume_id(data.url)
    if not resume_id:
        raise HTTPException(422, 'Вставьте ссылку на резюме вида https://hh.ru/resume/…')
    client_id, secret, redirect = hh_settings()
    if not client_id or not secret or not redirect:
        raise HTTPException(503, 'Вход через hh.ru пока не настроен. Можно скачать резюме на hh.ru в PDF и загрузить его здесь')
    nonce = secrets.token_urlsafe(24)
    signed = sign_state({
        'owner': user.id, 'resume': resume_id, 'nonce': nonce,
        'expires': now_ms() + HH_TIMEOUT * 1000, 'destination': data.destination,
    }, secret)
    response.set_cookie(HH_COOKIE, signed, max_age=HH_TIMEOUT, path=HH_CALLBACK, httponly=True,
                        secure=urlsplit(redirect).scheme == 'https', samesite='lax')
    query = urlencode({'response_type': 'code', 'client_id': client_id, 'redirect_uri': redirect, 'state': nonce})
    return {'authorizeUrl': f'https://hh.ru/oauth/authorize?{query}'}


def hh_document(data):
    title = tidy(data.get('title'))
    name = ' '.join(filter(None, (tidy(data.get(key)) for key in ('last_name', 'first_name', 'middle_name'))))
    contacts = {'name': tidy(name), 'role': title, 'city': tidy((data.get('area') or {}).get('name')), 'links': []}
    for item in (data.get('contact') or []):
        kind = (item.get('type') or {}).get('id')
        value = item.get('value')
        if kind == 'email' and not contacts.get('email'):
            contacts['email'] = tidy(value)
        if kind in {'cell', 'work', 'home', 'mobile'} and not contacts.get('phone'):
            contacts['phone'] = tidy(value.get('formatted') if isinstance(value, dict) else value)
    contacts['links'] = list(dict.fromkeys(
        tidy(item.get('url')) for item in (data.get('site') or []) if tidy(item.get('url'))
    ))[:30]
    experience = [
        {'title': tidy(job.get('position')), 'company': tidy(job.get('company')),
         'start': iso_date(job.get('start')), 'end': iso_date(job.get('end')),
         'bullets': nonempty_fields(tidy(job.get('description'), 30_000))[:80]}
        for job in (data.get('experience') or [])[:60]
    ]
    studies = data.get('education') or {}
    education = [
        {'school': tidy(study.get('name')), 'specialty': tidy(study.get('result') or study.get('organization')),
         'end': iso_date(str(study.get('year') or ''))}
        for study in ((studies.get('primary') or []) + (studies.get('elementary') or []))[:60]
    ]
    languages = [
        {'name': tidy(lang.get('name')), 'level': tidy((lang.get('level') or {}).get('name'))}
        for lang in (data.get('language') or [])[:30]
    ]
    return ResumeDraft(
        name=title[:200] or tidy(name, 200) or 'Резюме из hh.ru', source='hh',
        contacts=contacts, summary=tidy(data.get('skills'), 30_000),
        experience=experience, education=education, languages=languages,
        skills=[tidy(skill) for skill in (data.get('skill_set') or [])[:200] if tidy(skill)],
        file={'fileName': 'hh.ru'},
    )


def hh_back(path):
    response = RedirectResponse(path, status_code=303)
    response.delete_cookie(HH_COOKIE, path=HH_CALLBACK)
    return response


def hh_http_client():
    agent = os.getenv('HH_USER_AGENT', 'easy-sobes/0.1')
    return httpx.Client(timeout=12, headers={'User-Agent': agent, 'HH-User-Agent': agent})


@router.get('/hh/callback')
def finish_hh(request: Request, db: Db, user: CurrentUser,
              state: str = '', code: str = '', error: str = ''):
    client_id, secret, redirect = hh_settings()
    verified = verify_state(request.cookies.get(HH_COOKIE), state, user.id, secret)
    if verified is None:
        return hh_back('/resume?hhError=expired')
    resume_id, destination, expires = verified
    return_path = '/ot-i-do' if destination == 'vacancy' else '/resume'
    if expires < now_ms():
        return hh_back(f'{return_path}?hhError=expired')
    if error or not code:
        return hh_back(f'{return_path}?hhError=denied')
    try:
        with hh_http_client() as client:
            token = client.post(f'{HH_API}/token', data={
                'grant_type': 'authorization_code', 'client_id': client_id, 'client_secret': secret,
                'code': code, 'redirect_uri': redirect,
            })
            token.raise_for_status()
            access_token = token.json()['access_token']
            got = client.get(f'{HH_API}/resumes/{resume_id}', headers={'Authorization': f'Bearer {access_token}'})
            if got.status_code in {403, 404}:
                return hh_back(f'{return_path}?hhError=missing')
            got.raise_for_status()
            body = got.json()
        if body.get('can_view_full_info') is False:
            return hh_back(f'{return_path}?hhError=missing')
        draft = hh_document(body)
    except (httpx.HTTPError, KeyError, TypeError, ValueError, AttributeError):
        return hh_back(f'{return_path}?hhError=unavailable')
    try:
        record = create_record(db, user, draft)
    except HTTPException as failure:
        if destination == 'vacancy' and failure.status_code == 413:
            return hh_back(f'{return_path}?hhError=unavailable')
        raise
    if destination == 'vacancy':
        return hh_back(f'{return_path}?resumeImported={record.id}')
    return hh_back(f'/resume/{record.id}')
