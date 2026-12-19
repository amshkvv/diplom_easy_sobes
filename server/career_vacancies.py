"""HeadHunter vacancies, bookmarks, and reviewable profile matches."""

import asyncio
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor

import httpx
from fastapi import APIRouter, HTTPException, Response
from pydantic import Field
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from accounts import CurrentUser, Db
from career_data import CareerSettings, CareerSource, CareerVacancy, STACK_LABELS, lock_owner, require_stack, settings_view
from career_sources import INTERVIEW_SKILL_SOURCES, normalized, profile_assessment_sources, profile_skills
from database import SessionLocal
from interview_ai import AIResult
from models import now_ms
from resume_store import ResumeRecord
from vacancy_link_import import _format_vacancy, _hh_api_facts

router = APIRouter(prefix='/api/career')
log = logging.getLogger(__name__)
REFRESH_MS = 15 * 60 * 1000
QUERY_BY_STACK = {'ios': 'iOS разработчик', 'frontend': 'Frontend разработчик', 'backend': 'Backend разработчик'}
HH_ID = re.compile(r'[0-9]{1,24}')


class SettingsUpdate(AIResult):
    stack: str = Field(max_length=50)
    query: str = Field(default='', max_length=160)
    alerts: bool = False


class FavoriteUpdate(AIResult):
    favorite: bool


def workspace(db: Db, user_id: str):
    settings = db.get(CareerSettings, user_id)
    active = settings.stack if settings else None
    count = len(db.scalars(select(CareerVacancy.id).where(
        CareerVacancy.user_id == user_id, CareerVacancy.stack == active,
        CareerVacancy.notified.is_(True), CareerVacancy.seen.is_(False), CareerVacancy.archived.is_(False),
        CareerVacancy.confidence > 75,
    )).all()) if active and settings.alerts else 0
    return {'settings': settings_view(settings), 'unread': count}


@router.get('/workspace')
def get_workspace(db: Db, user: CurrentUser):
    return workspace(db, user.id)


@router.put('/workspace')
def set_workspace(payload: SettingsUpdate, db: Db, user: CurrentUser):
    require_stack(db, user.id, payload.stack)
    lock_owner(db, user.id)
    row = db.get(CareerSettings, user.id)
    if row is None:
        row = CareerSettings(user_id=user.id)
        db.add(row)
    query = payload.query.strip()
    if row.stack != payload.stack or row.query != query or row.alerts != payload.alerts:
        row.refreshed_at = None
    row.stack, row.query, row.alerts = payload.stack, query, payload.alerts
    db.commit()
    return workspace(db, user.id)


def vacancy_view(row: CareerVacancy):
    return {
        'id': row.id, 'stack': row.stack, 'title': row.data['title'], 'company': row.data['company'],
        'url': row.data['url'], 'area': row.data['area'], 'published': row.data['published'],
        'matches': row.data['matches'], 'gaps': row.data['gaps'], 'readiness': row.confidence,
        'archived': row.archived, 'favorite': row.favorite, 'unread': row.notified and not row.seen,
    }


def vacancy_rows(db: Db, user_id: str, stack: str, *, favorite: bool = False):
    query = select(CareerVacancy).where(CareerVacancy.user_id == user_id, CareerVacancy.stack == stack)
    if favorite:
        query = query.where(CareerVacancy.favorite.is_(True))
    return db.scalars(query.order_by(CareerVacancy.archived, CareerVacancy.confidence.desc().nulls_last(),
                                    CareerVacancy.updated_at.desc()).limit(100)).all()


def matches_for_vacancy(required: list[str], skills: dict[str, str]) -> tuple[list[dict], list[str], int | None]:
    terms = {normalized(name): name.strip() for name in required if name.strip()}
    matches, gaps = [], []
    for key, name in terms.items():
        if key in skills:
            matches.append({'name': name, 'source': skills[key]})
        else:
            gaps.append(name)
    return matches, gaps, len(matches) * 100 // len(terms) if terms else None


def hh_app_token() -> str:
    return os.getenv('HH_APP_ACCESS_TOKEN', '').strip()


def fetch_vacancies(query: str, tracked: list[str]) -> tuple[set[str], dict[str, dict | None]]:
    token = hh_app_token()
    if not token:
        raise HTTPException(503, 'Для обновления подборки нужно подключить приложение hh.ru. Сохранённые вакансии доступны.')
    user_agent = os.getenv('HH_USER_AGENT', 'easy-sobes/0.1')
    with httpx.Client(base_url='https://api.hh.ru', headers={
        'Accept': 'application/json', 'HH-User-Agent': user_agent, 'User-Agent': user_agent,
        'Authorization': f'Bearer {token}',
    }, timeout=7) as client:
        response = client.get('/vacancies', params={'text': query, 'per_page': 16, 'order_by': 'publication_time'})
        fresh = [str(item['id']) for item in response.raise_for_status().json()['items']]
        ids = list(dict.fromkeys([*fresh, *tracked]))
        ids = [external_id for external_id in ids if HH_ID.fullmatch(external_id)]

        def fetch(external_id: str):
            response = client.get(f'/vacancies/{external_id}')
            return external_id, None if response.status_code == 404 else response.raise_for_status().json()

        with ThreadPoolExecutor(max_workers=4) as pool:
            return set(fresh), dict(pool.map(fetch, ids))


@router.get('/favorites')
def list_favorites(db: Db, user: CurrentUser):
    rows = db.scalars(select(CareerVacancy).where(
        CareerVacancy.user_id == user.id, CareerVacancy.favorite.is_(True),
    ).order_by(CareerVacancy.archived, CareerVacancy.updated_at.desc()).limit(100))
    profiles: dict[str, dict[str, set[str]]] = {}
    favorites = []
    for row in rows:
        chances = None
        if not row.archived:
            if row.stack not in profiles:
                profiles[row.stack] = profile_assessment_sources(db, user.id, row.stack)
            chances = vacancy_chance_view(row, profiles[row.stack])
        favorites.append({**vacancy_view(row), 'chances': chances})
    return favorites


@router.get('/stacks/{stack}/vacancies')
def list_vacancies(stack: str, db: Db, user: CurrentUser, favorite: bool = False):
    require_stack(db, user.id, stack)
    return [vacancy_view(row) for row in vacancy_rows(db, user.id, stack, favorite=favorite)]


@router.post('/vacancies/refresh')
def refresh_vacancies(db: Db, user: CurrentUser):
    return refresh_account_vacancies(db, user.id)


def refresh_account_vacancies(db: Session, user_id: str, *, background: bool = False):
    row = db.get(CareerSettings, user_id)
    if row is None or row.stack is None:
        return {'items': [], **workspace(db, user_id)}
    stack = row.stack
    require_stack(db, user_id, stack)
    lock_owner(db, user_id)
    db.refresh(row)
    if row.stack != stack or (background and not row.alerts) or (row.refreshed_at and now_ms() - row.refreshed_at < REFRESH_MS):
        return {'items': [vacancy_view(item) for item in vacancy_rows(db, user_id, stack)], **workspace(db, user_id)}
    last_refresh = row.refreshed_at
    checked_at = now_ms()
    row.refreshed_at = checked_at
    query = row.query
    role = QUERY_BY_STACK.get(stack, STACK_LABELS[stack])
    tracked = list(db.scalars(select(CareerVacancy.external_id).where(
        CareerVacancy.user_id == user_id,
        or_(CareerVacancy.favorite.is_(True), (CareerVacancy.stack == stack) & CareerVacancy.notified.is_(True)),
    ).order_by(CareerVacancy.updated_at).limit(12)))
    db.commit()
    search = f'({role}) AND ({query})' if query else role
    try:
        fresh, feed = fetch_vacancies(search, tracked)
    except (HTTPException, httpx.HTTPError, AttributeError, KeyError, TypeError, ValueError) as error:
        if not background:
            lock_owner(db, user_id)
            settings = db.get(CareerSettings, user_id, populate_existing=True)
            if settings and settings.refreshed_at == checked_at:
                settings.refreshed_at = last_refresh
                db.commit()
        if isinstance(error, HTTPException):
            raise
        raise HTTPException(502, 'hh.ru временно не отвечает. Сохранённые вакансии доступны.') from error
    lock_owner(db, user_id)
    settings = db.get(CareerSettings, user_id, populate_existing=True)
    if not settings or settings.stack != stack or settings.query != query or settings.refreshed_at != checked_at:
        return {'items': [vacancy_view(item) for item in vacancy_rows(db, user_id, stack)], **workspace(db, user_id)}
    saved = {}
    for item in db.scalars(select(CareerVacancy).where(
        CareerVacancy.user_id == user_id, CareerVacancy.external_id.in_(feed),
        or_(CareerVacancy.stack == stack, CareerVacancy.favorite.is_(True)),
    )):
        if item.stack == stack:
            saved[item.external_id] = item
        else:
            payload = feed[item.external_id]
            item.archived = payload is None or payload.get('archived') is True
            item.updated_at = checked_at
    skills = profile_skills(db, user_id, stack)
    for external_id, vacancy in feed.items():
        current = saved.get(external_id)
        if vacancy is None:
            if current:
                current.archived, current.updated_at = True, checked_at
            continue
        required = [item['name'] for item in vacancy.get('key_skills') or [] if isinstance(item.get('name'), str)]
        matches, gaps, readiness = matches_for_vacancy(required, skills)
        employer = vacancy.get('employer') or {}
        entry = _format_vacancy(vacancy.get('name'), vacancy.get('description'), vacancy.get('key_skills'),
                                _hh_api_facts(vacancy), employer=employer.get('name'))
        if not entry:
            continue
        if current is None and external_id not in fresh:
            continue
        if current is None:
            current = CareerVacancy(user_id=user_id, stack=stack, external_id=external_id)
            db.add(current)
        current.data = {
            'title': entry.title, 'company': employer.get('name') or '',
            'url': f'https://hh.ru/vacancy/{external_id}', 'area': (vacancy.get('area') or {}).get('name') or '',
            'published': vacancy.get('published_at'), 'text': entry.text, 'matches': matches, 'gaps': gaps,
        }
        current.confidence = readiness
        current.archived = vacancy.get('archived') is True
        current.updated_at = checked_at
        if settings.alerts and not current.archived and readiness is not None and readiness > 75:
            if not current.notified:
                current.seen = False
            current.notified = True
    db.commit()
    return {'items': [vacancy_view(item) for item in vacancy_rows(db, user_id, stack)], **workspace(db, user_id)}


def scan_due_accounts(session_factory=SessionLocal) -> None:
    cutoff = now_ms() - REFRESH_MS
    with session_factory() as db:
        ids = db.scalars(select(CareerSettings.user_id).where(
            CareerSettings.alerts.is_(True), CareerSettings.stack.is_not(None),
            or_(CareerSettings.refreshed_at.is_(None), CareerSettings.refreshed_at <= cutoff),
        ).order_by(CareerSettings.refreshed_at.asc().nulls_first(), CareerSettings.user_id).limit(8)).all()
    for user_id in ids:
        with session_factory() as db:
            try:
                refresh_account_vacancies(db, user_id, background=True)
            except HTTPException as error:
                log.info('Scheduled vacancy refresh returned status %s', error.status_code)


async def scan_vacancies_periodically() -> None:
    while True:
        await asyncio.sleep(180)
        if hh_app_token():
            try:
                await asyncio.to_thread(scan_due_accounts)
            except Exception:
                log.exception('Scheduled vacancy refresh failed')


def own_vacancy(db: Db, user_id: str, vacancy_id: str) -> CareerVacancy:
    row = db.scalar(select(CareerVacancy).where(CareerVacancy.id == vacancy_id, CareerVacancy.user_id == user_id))
    if row is None:
        raise HTTPException(404, 'Вакансия не найдена')
    return row


@router.put('/vacancies/{vacancy_id}/favorite')
def update_favorite(vacancy_id: str, payload: FavoriteUpdate, db: Db, user: CurrentUser):
    row = own_vacancy(db, user.id, vacancy_id)
    row.favorite = payload.favorite
    db.commit()
    return vacancy_view(row)


@router.get('/vacancies/{vacancy_id}/chances')
def vacancy_chances(vacancy_id: str, db: Db, user: CurrentUser):
    row = own_vacancy(db, user.id, vacancy_id)
    if not row.favorite or row.archived:
        raise HTTPException(409, 'Расчёт доступен для открытой вакансии в избранном')
    return vacancy_chance_view(row, profile_assessment_sources(db, user.id, row.stack))


def vacancy_chance_view(row: CareerVacancy, sources: dict[str, set[str]]) -> dict:
    names = [*(match['name'] for match in row.data['matches']), *row.data['gaps']]
    requirements = {normalized(name): name for name in names if name.strip()}
    matched = [
        {'name': name, 'sources': sorted(sources[skill])}
        for skill, name in requirements.items() if skill in sources
    ]
    verified = sum(bool(set(item['sources']) & INTERVIEW_SKILL_SOURCES) for item in matched)
    total = len(requirements)
    return {
        'id': row.id,
        'required': total,
        'matched': len(matched),
        'verified': verified,
        'fit': len(matched) * 100 // total if total else None,
        'interview': verified * 100 // total if total else None,
        'sources': sorted({source for item in matched for source in item['sources']}),
        'matches': matched,
        'gaps': [name for skill, name in requirements.items() if skill not in sources],
    }


@router.get('/vacancies/{vacancy_id}/draft')
def vacancy_draft(vacancy_id: str, db: Db, user: CurrentUser):
    row = own_vacancy(db, user.id, vacancy_id)
    latest = db.scalar(select(CareerSource).where(
        CareerSource.user_id == user.id, CareerSource.stack == row.stack, CareerSource.kind == 'resume',
    ).order_by(CareerSource.created_at.desc(), CareerSource.id.desc()).limit(1))
    resume_id = latest.data.get('resumeId') if latest else None
    if resume_id and not db.scalar(select(ResumeRecord.id).where(
        ResumeRecord.id == resume_id, ResumeRecord.user_id == user.id,
    )):
        resume_id = None
    return {**vacancy_view(row), 'text': row.data['text'], 'resumeId': resume_id}


@router.get('/notifications')
def get_notifications(db: Db, user: CurrentUser):
    settings = db.get(CareerSettings, user.id)
    if not settings or not settings.stack or not settings.alerts:
        return []
    rows = db.scalars(select(CareerVacancy).where(
        CareerVacancy.user_id == user.id, CareerVacancy.stack == settings.stack, CareerVacancy.notified.is_(True),
        CareerVacancy.archived.is_(False), CareerVacancy.confidence > 75,
    ).order_by(CareerVacancy.seen, CareerVacancy.updated_at.desc()).limit(30))
    return [vacancy_view(row) for row in rows]


@router.post('/notifications/read', status_code=204)
def read_notifications(db: Db, user: CurrentUser):
    settings = db.get(CareerSettings, user.id)
    if settings and settings.stack:
        for row in db.scalars(select(CareerVacancy).where(
            CareerVacancy.user_id == user.id, CareerVacancy.stack == settings.stack,
            CareerVacancy.notified.is_(True), CareerVacancy.seen.is_(False),
        )):
            row.seen = True
        db.commit()
    return Response(status_code=204)
