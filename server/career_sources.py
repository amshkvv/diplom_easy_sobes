"""Attach actual resume versions and account-owned GitHub projects to a stack."""

import base64
import re
from urllib.parse import quote
from uuid import UUID

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from accounts import CurrentUser, Db
from career_data import CareerSource, lock_owner, own_source, require_stack, source_view
from github_auth import API_URL, GITHUB_HEADERS
from github_projects import REPO_NAME
from learner_intake import latest_session
from models import GitHubIdentity, TrainingRun
from resume_store import own_resume

router = APIRouter(prefix='/api/career')


def normalized(text: str) -> str:
    return ' '.join(text.casefold().split())


def resume_snapshot(data: dict) -> dict[str, list[str]]:
    hidden = set(data.get('hidden') or ())
    sections = {
        'Навыки': ('skills', data.get('skills') or []),
        'О себе': ('summary', [data.get('summary') or '']),
        'Опыт': ('experience', [
            ' · '.join(filter(None, (job.get('company'), job.get('title'), job.get('start'), job.get('end'))))
            for job in data.get('experience') or []
        ] + [
            f'{job.get("company") or job.get("title") or "Опыт"} · {bullet}'
            for job in data.get('experience') or [] for bullet in job.get('bullets') or [] if bullet.strip()
        ]),
        'Образование': ('education', [
            ' · '.join(filter(None, (item.get('school'), item.get('level'), item.get('specialty'), item.get('start'), item.get('end'))))
            for item in data.get('education') or []
        ]),
        'Языки': ('languages', [
            ' · '.join(filter(None, (item.get('name'), item.get('level'))))
            for item in data.get('languages') or []
        ]),
    }
    return {
        label: list({normalized(value): value.strip() for value in values if value.strip()}.values())
        for label, (key, values) in sections.items() if key not in hidden
    }


def resume_changes(previous: dict[str, list[str]], current: dict[str, list[str]]) -> list[dict]:
    changes = []
    for label in dict.fromkeys([*current, *previous]):
        old = {normalized(value): value for value in previous.get(label, [])}
        new = {normalized(value): value for value in current.get(label, [])}
        added = [value for key, value in new.items() if key not in old]
        removed = [value for key, value in old.items() if key not in new]
        if added or removed:
            changes.append({'section': label, 'added': added, 'removed': removed})
    return changes


class AttachResume(BaseModel):
    resumeId: UUID
    previousResumeId: UUID | None = None


@router.post('/stacks/{stack}/resume')
def attach_resume(stack: str, payload: AttachResume, db: Db, user: CurrentUser):
    require_stack(db, user.id, stack)
    lock_owner(db, user.id)
    current = own_resume(db, user, str(payload.resumeId))
    snapshot = resume_snapshot(current.data)
    previous = db.scalar(select(CareerSource).where(
        CareerSource.user_id == user.id, CareerSource.stack == stack, CareerSource.kind == 'resume',
    ).order_by(CareerSource.created_at.desc(), CareerSource.id.desc()).limit(1))
    if previous and previous.data.get('resumeId') == current.id and previous.data.get('snapshot') == snapshot:
        return source_view(previous)
    if payload.previousResumeId == payload.resumeId:
        raise HTTPException(422, 'Выбери другую версию для сравнения')
    before = own_resume(db, user, str(payload.previousResumeId)) if payload.previousResumeId else None
    prior_snapshot = resume_snapshot(before.data) if before else previous.data['snapshot'] if previous else {}
    row = CareerSource(user_id=user.id, stack=stack, kind='resume', title=current.data.get('name', 'Резюме'), data={
        'resumeId': current.id,
        'previousTitle': before.data.get('name') if before else previous.title if previous else None,
        'snapshot': snapshot,
        'skills': snapshot.get('Навыки', []),
        'changes': resume_changes(prior_snapshot, snapshot),
    })
    db.add(row)
    db.commit()
    return source_view(row)


def profile_skills(db: Db, user_id: str, stack: str, *, exclude_source_id: str | None = None) -> dict[str, str]:
    confirmed: dict[str, str] = {}
    diagnostic = latest_session(db, user_id, stack)
    if diagnostic:
        report = diagnostic.settings.get('intakeResult', {}).get('diagnostic', {})
        for item in report.get('technologies', []):
            if item.get('status') == 'confirmed':
                confirmed[normalized(item['name'])] = 'Скрининг'
        for item in report.get('topics', []):
            if item.get('status') == 'confirmed':
                confirmed[normalized(item['label'])] = 'Скрининг'
    rows = db.scalars(select(CareerSource).where(
        CareerSource.user_id == user_id, CareerSource.stack == stack,
    ).order_by(CareerSource.created_at.desc(), CareerSource.id.desc()))
    has_resume = False
    for row in rows:
        if row.id == exclude_source_id:
            continue
        if row.kind == 'resume':
            if has_resume:
                continue
            has_resume = True
        label = {'resume': 'Резюме', 'github': 'GitHub', 'project': 'Проект пользователя'}.get(row.kind)
        for skill in row.data.get('skills', []):
            if label:
                confirmed.setdefault(normalized(skill), label)
        for finding in row.data.get('findings', []):
            if finding['status'] == 'confirmed' and finding['verdict'] == 'confirmed':
                confirmed[normalized(finding['skill'])] = 'Запись собеседования'
    if not has_resume and diagnostic:
        for skill in (diagnostic.settings.get('intakeResume') or {}).get('skills', []):
            confirmed.setdefault(normalized(skill), 'Резюме со скрининга')
    return confirmed


INTERVIEW_SKILL_SOURCES = frozenset({
    'Скрининг', 'Запись собеседования', 'Тренировка', 'Собеседование на сервисе',
})


def profile_assessment_sources(db: Session, user_id: str, stack: str) -> dict[str, set[str]]:
    from vacancy_preparation import (
        MAX_TRAINING_MISTAKES, MIN_TRAINING_QUESTIONS, THRESHOLDS, interview_evidence, latest_by_topic,
    )

    sources = {skill: {source} for skill, source in profile_skills(db, user_id, stack).items()}
    interviews = [item for item in interview_evidence(db, user_id, stack=stack) if item['score'] is not None]
    for item in latest_by_topic(interviews).values():
        if item['score'] >= THRESHOLDS[item['grade']]:
            sources.setdefault(normalized(item['topic']), set()).add('Собеседование на сервисе')

    assessed_topics = set()
    runs = db.scalars(select(TrainingRun).where(
        TrainingRun.user_id == user_id, TrainingRun.stack == stack,
    ).order_by(TrainingRun.completed_at.desc(), TrainingRun.id.desc()))
    for run in runs:
        outcomes = {}
        for item in run.items:
            topic = run.vacancy_topic or item.get('topic')
            if topic and item.get('outcome') is not None:
                outcomes.setdefault(normalized(topic), []).append(item['outcome'])
        for topic, answers in outcomes.items():
            if topic in assessed_topics or len(answers) < MIN_TRAINING_QUESTIONS:
                continue
            assessed_topics.add(topic)
            mistakes = len(answers) - answers.count('correct')
            if mistakes <= MAX_TRAINING_MISTAKES:
                sources.setdefault(topic, set()).add('Тренировка')
    return sources


MANIFEST_PATTERNS = {
    'React': r'\breact\b', 'TypeScript': r'\btypescript\b', 'Next.js': r'["\x27]next["\x27]',
    'Vue': r'\bvue\b', 'Svelte': r'\bsvelte\b', 'Angular': r'@angular/', 'Vitest': r'\bvitest\b',
    'Playwright': r'\bplaywright\b', 'FastAPI': r'\bfastapi\b', 'Django': r'\bdjango\b',
    'SQLAlchemy': r'\bsqlalchemy\b', 'pytest': r'\bpytest\b', 'Spring': r'\borg\.springframework\b',
    'Redis': r'\bredis\b', 'PostgreSQL': r'\b(postgresql|psycopg|asyncpg)\b',
    'SwiftUI': r'\bSwiftUI\b', 'UIKit': r'\bUIKit\b', 'Swift Package Manager': r'\bPackageDescription\b',
}
REPO_FILES = ('package.json', 'pyproject.toml', 'requirements.txt', 'go.mod', 'pom.xml', 'Package.swift',
              'Cargo.toml', 'build.gradle.kts', 'Dockerfile', 'README.md')
SOURCE_FILE = re.compile(r'\.(?:[cm]?[jt]sx?|py|go|swift|java|kts?|rs|sql)$', re.I)
SOURCE_FOCUS = re.compile(r'api|route|controller|test|cache|database|model|service|store|app|view|auth', re.I)
SOURCE_EVIDENCE = (
    ('FastAPI', 'HTTP-эндпоинты FastAPI', r'\b(?:from|import) fastapi\b[\s\S]*?@\w+\.(get|post|patch|put|delete)\('),
    ('React', 'Компонент React с управлением состоянием', r'\bfrom\s+[\x27"]react[\x27"][\s\S]*?\buse(?:State|Reducer)\('),
    ('SwiftUI', 'Экран SwiftUI', r'\bimport SwiftUI\b[\s\S]*?\bvar body:\s*some View\b'),
    ('UIKit', 'Экран UIKit', r'\bclass\s+\w+\s*:\s*UIViewController\b'),
    ('pytest', 'Тест с фикстурой или параметризацией pytest', r'@pytest\.(?:fixture|mark\.parametrize)\b'),
    ('Spring', 'HTTP-контроллер Spring', r'@RestController\b'),
    ('SQL', 'Запросы или изменения схемы SQL', r'\b(?:CREATE TABLE|ALTER TABLE|GROUP BY|JOIN\s+\w+)\b'),
    ('Redis', 'Операции с Redis', r'\b(?:redis(?:_client)?|cache_client)\.(?:get|set|setex|expire|delete|hset)\('),
)


def repo_file_text(client: httpx.Client, repo_path: str, filename: str) -> str:
    response = client.get(f'{repo_path}/contents/{quote(filename)}')
    if response.status_code == 404:
        return ''
    item = response.raise_for_status().json()
    if item.get('encoding') != 'base64' or item.get('size', 0) > 64_000:
        return ''
    return base64.b64decode(item.get('content', '')).decode('utf-8', errors='replace')


def inspect_repo_code(client: httpx.Client, repo_path: str, branch: str) -> tuple[list[dict], list[str]]:
    response = client.get(f'{repo_path}/git/trees/{quote(branch, safe="")}', params={'recursive': '1'})
    if response.status_code in (404, 409):
        return [], []
    entries = [
        item['path'] for item in response.raise_for_status().json().get('tree', [])
        if item.get('type') == 'blob' and item.get('mode') in ('100644', '100755')
        and 0 < item.get('size', 0) <= 64_000 and SOURCE_FILE.search(item['path'])
        and item['path'] not in REPO_FILES
        and not set(item['path'].split('/')) & {'node_modules', 'vendor', 'dist', 'build', 'fixtures'}
    ]
    entries.sort(key=lambda path: (not SOURCE_FOCUS.search(path), path.count('/'), path))
    artifacts, skills = [], []
    for path in entries[:8]:
        findings = []
        text = repo_file_text(client, repo_path, path)
        for skill, label, pattern in SOURCE_EVIDENCE:
            match = re.search(pattern, text)
            if match:
                # The references point to source lines, without copying repository code into the profile.
                line = text.count('\n', 0, match.start()) + 1
                findings.append(f'{label} (строка {line})')
                skills.append(skill)
        if findings:
            artifacts.append({'file': path, 'excerpt': ' · '.join(findings)})
    return artifacts, skills


def inspect_github_project(identity: GitHubIdentity, name: str) -> tuple[str, str, list[dict], list[str]]:
    repo_path = f'/repos/{quote(identity.login, safe="")}/{quote(name, safe="")}'
    with httpx.Client(base_url=API_URL, headers=GITHUB_HEADERS, timeout=6) as client:
        response = client.get(repo_path)
        if response.status_code == 404:
            raise HTTPException(404, 'Публичный репозиторий не найден')
        repo = response.raise_for_status().json()
        if repo.get('fork') or repo.get('private') or repo.get('owner', {}).get('id') != identity.github_id:
            raise HTTPException(404, 'Выбери собственный публичный репозиторий')
        root = client.get(repo_path + '/contents').raise_for_status().json()
        entries = {item['name'] for item in root if item.get('type') == 'file' and item.get('size', 0) <= 64_000}
        artifacts = []
        skills = [repo['language']] if repo.get('language') else []
        for filename in REPO_FILES:
            if filename not in entries:
                continue
            text = repo_file_text(client, repo_path, filename)
            if not text:
                continue
            if filename == 'README.md':
                excerpt = '\n'.join(line for line in text.splitlines() if line.strip() and not line.startswith('[!'))[:700]
                if excerpt:
                    artifacts.append({'file': filename, 'excerpt': excerpt})
            elif filename == 'Dockerfile':
                skills.append('Docker')
                artifacts.append({'file': filename, 'excerpt': 'В проекте описана сборка контейнера.'})
            else:
                found = [label for label, pattern in MANIFEST_PATTERNS.items() if re.search(pattern, text, re.I)]
                skills.extend(found)
                if found:
                    artifacts.append({'file': filename, 'excerpt': ', '.join(found)})
        if repo.get('default_branch'):
            code_artifacts, code_skills = inspect_repo_code(client, repo_path, repo['default_branch'])
            artifacts.extend(code_artifacts)
            skills.extend(code_skills)
    return repo['name'], (repo.get('description') or '')[:320], artifacts, list(dict.fromkeys(skills))


class AttachProject(BaseModel):
    name: str = Field(max_length=100)


class ManualProject(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=3000)
    skills: list[str] = Field(default_factory=list, max_length=30)


@router.post('/stacks/{stack}/project', status_code=201)
def add_project(stack: str, payload: ManualProject, db: Db, user: CurrentUser):
    require_stack(db, user.id, stack)
    title, description = payload.title.strip(), payload.description.strip()
    if not title or not description or any(len(skill) > 80 for skill in payload.skills):
        raise HTTPException(422, 'Укажи название, описание и названия технологий')
    skills = list({normalized(skill): skill.strip() for skill in payload.skills if skill.strip()}.values())
    row = CareerSource(user_id=user.id, stack=stack, kind='project', title=title, data={
        'description': description, 'skills': skills,
    })
    db.add(row)
    db.commit()
    return source_view(row)


@router.post('/stacks/{stack}/github')
def attach_project(stack: str, payload: AttachProject, db: Db, user: CurrentUser):
    require_stack(db, user.id, stack)
    identity = db.get(GitHubIdentity, user.id)
    if not identity:
        raise HTTPException(409, 'Сначала подключи GitHub в настройках аккаунта')
    if not REPO_NAME.fullmatch(payload.name) or payload.name in ('.', '..'):
        raise HTTPException(422, 'Некорректное имя репозитория')
    try:
        title, description, artifacts, skills = inspect_github_project(identity, payload.name)
    except (httpx.HTTPError, ValueError, TypeError, KeyError) as error:
        raise HTTPException(502, 'GitHub не отдал данные проекта. Попробуй позже.') from error
    lock_owner(db, user.id)
    url = f'https://github.com/{quote(identity.login, safe="")}/{quote(title, safe="")}'
    previous = next((row for row in db.scalars(select(CareerSource).where(
        CareerSource.user_id == user.id, CareerSource.stack == stack, CareerSource.kind == 'github',
    )) if row.data.get('url') == url), None)
    if previous and all(previous.data[key] == value for key, value in {
        'description': description, 'artifacts': artifacts, 'skills': skills,
    }.items()):
        return source_view(previous)
    known = profile_skills(db, user.id, stack, exclude_source_id=previous.id if previous else None)
    row = previous or CareerSource(user_id=user.id, stack=stack, kind='github', title=title)
    row.data = {
        'url': url, 'description': description, 'artifacts': artifacts, 'skills': skills,
        'newSkills': [skill for skill in skills if normalized(skill) not in known],
    }
    db.add(row)
    db.commit()
    return source_view(row)


@router.get('/sources')
def list_sources(db: Db, user: CurrentUser):
    rows = db.scalars(select(CareerSource).where(CareerSource.user_id == user.id)
                      .order_by(CareerSource.created_at.desc(), CareerSource.id.desc()).limit(300))
    return [source_view(row, summary=True) for row in rows]


@router.get('/sources/{source_id}')
def get_source(source_id: str, db: Db, user: CurrentUser):
    return source_view(own_source(db, user.id, source_id))
