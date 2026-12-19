import json
import re
import unicodedata
from functools import cache
from pathlib import Path


@cache
def company_catalog() -> list[dict]:
    return json.loads((Path(__file__).resolve().parents[1] / 'shared' / 'company-interviews.json').read_bytes())


def employer_key(value: str) -> str:
    value = unicodedata.normalize('NFKC', value).casefold().replace('ё', 'е')
    value = re.sub(r'^(?:ао|пао|ооо|зао)\b\s*', '', value)
    return ' '.join(re.sub(r'[^\w]+', ' ', value).split())


_EMPLOYER_LINE = re.compile(r'(?:^|[.!?][ \t]+)[ \t#]*(?:компания|работодатель|hiring organization|employer)'
                            r'[ \t]*[:—–][ \t]*([^\n]{1,160}?)(?=[.!?][ \t]+|$)', re.I | re.M)
_INTRO = re.compile(r'(?:^|[.!?\n])\s*(?:мы\s*[—–-]\s*|(?:команда|вакансия в|работа в|о компании)\s+)([^\n.!?]{1,100})', re.I)
_EMPLOYER_SENTENCE = re.compile(r'^[ \t#]*([^\n!?:;]{1,100}?)\s+(?:ищет|приглашает|набирает)\b', re.I | re.M)
_BACKEND_LANGUAGE = re.compile(r'(?<![\w-])(?:golang|go|java|python|c#|\.net)(?![\w-])', re.I)
_TITLE_AFFILIATION = re.compile(r'(?:\b(?:в|at)\s+([^()]+)|\(([^()]+)\))\s*$', re.I)
_TEAM_PREFIX = re.compile(r'^(?:финтех[- –—]стартап[ауе]?|команд[ауе]|проект[ае]?)\s+', re.I)
_GENERIC_EMPLOYERS = {'финтех', 'fintech'}


def _company_by_name(name: str) -> dict | None:
    key = employer_key(name)
    return next((company for company in company_catalog()
                 if key in {employer_key(alias) for alias in (company['name'], *company['aliases'])}), None)


def guess_employer(text: str, title: str | None = None) -> str | None:
    tagged = _EMPLOYER_LINE.search(text)
    tagged_name = tagged[1].strip() if tagged else None
    if tagged_name and employer_key(tagged_name) not in _GENERIC_EMPLOYERS:
        return tagged_name
    if title and (suffix := _TITLE_AFFILIATION.search(title)):
        if company := _company_by_name(_TEAM_PREFIX.sub('', suffix[1] or suffix[2])):
            return company['name']
    names = set()
    for match in _EMPLOYER_SENTENCE.finditer(text[:1200]):
        if company := _company_by_name(match[1]):
            names.add(company['name'])
    for match in _INTRO.finditer(text[:1200]):
        phrase = employer_key(match[1])
        for company in company_catalog():
            if any(phrase == alias or phrase.startswith(alias + ' ')
                   for alias in map(employer_key, (company['name'], *company['aliases']))):
                names.add(company['name'])
    return names.pop() if len(names) == 1 else tagged_name


def resolve_employer(employer: str | None, text: str, title: str | None = None) -> str | None:
    if employer and employer_key(employer) not in _GENERIC_EMPLOYERS:
        return employer
    return guess_employer(text, title) or employer


def vacancy_company(employer: str | None, text: str, stack: str, title: str | None = None) -> dict | None:
    name = resolve_employer(employer, text, title)
    if not name:
        return None
    company = _company_by_name(name)
    if not company:
        return {'id': None, 'name': name, 'profile': None, 'sources': []}
    profiles = company['profiles']
    profile = profiles.get(stack)
    if stack == 'backend':
        tags = _BACKEND_LANGUAGE.findall(title or '') or _BACKEND_LANGUAGE.findall(text)
        tags = {{'golang': 'go', '.net': 'csharp', 'c#': 'csharp'}.get(word.casefold(), word.casefold()) for word in tags}
        if len(tags) == 1:
            profile = profiles.get(f'backend-{tags.pop()}') or profile
    profile = profile or profiles.get('general')
    return {'id': company['id'], 'name': company['name'], 'profile': profile, 'sources': company['sources']}
