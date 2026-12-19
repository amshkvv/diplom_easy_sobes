import re
from urllib.parse import quote

import httpx
from fastapi import APIRouter, HTTPException, Response
from sqlalchemy import select

from accounts import CurrentUser, Db
from github_auth import API_URL, GITHUB_HEADERS, github_user
from learner_intake import latest_session
from models import GitHubIdentity, InterviewResult, TrainingRun, now_ms

router = APIRouter(prefix='/api/learner-profiles')
CACHE_TTL_MS = 15 * 60 * 1000
REPO_NAME = re.compile(r'[\w.-]{1,100}', re.ASCII)

# Languages that identify a direction on their own. General-purpose languages
# also need a repository topic before they count towards a specialization.
LANGUAGES = {
    'ios': {'swift', 'objective-c'},
    'flutter': {'dart'},
    'kotlin': {'kotlin'},
    'frontend': {'html', 'css', 'vue', 'svelte'},
    'python': {'python'},
    'java': {'java'},
    'go': {'go'},
    'csharp': {'c#'},
    'cpp': {'c', 'c++'},
    'php': {'php'},
    'ruby': {'ruby'},
    '1c': {'1c enterprise'},
    'blockchain': {'solidity'},
}
TOPICS = {
    'ios': {'swiftui', 'uikit', 'iphone'},
    'android': {'jetpack-compose', 'android-app', 'android-development'},
    'frontend': {'react', 'reactjs', 'nextjs', 'angular', 'vuejs', 'web-frontend'},
    'backend': {'server', 'rest-api', 'fastapi', 'django', 'spring-boot', 'expressjs', 'nestjs', 'aspnet-core'},
    'nodejs': {'node', 'node-js', 'expressjs', 'nestjs'},
    'go': {'golang'},
    'csharp': {'c-sharp', 'dotnet'},
    'qa': {'test-automation', 'selenium', 'playwright', 'quality-assurance'},
    'devops': {'infrastructure-as-code', 'terraform', 'ansible', 'gitops'},
    'sre': {'sre', 'platform-engineering', 'site-reliability-engineering'},
    'dba': {'database-administration', 'dba'},
    'embedded': {'embedded-systems', 'arduino', 'esp32', 'iot'},
    'gamedev': {'game-dev', 'game-development', 'unity', 'unreal-engine', 'godot'},
    'blockchain': {'web3', 'ethereum', 'smart-contracts'},
    'security': {'cybersecurity', 'infosec', 'application-security'},
    'ml': {'machine-learning', 'deep-learning', 'pytorch', 'tensorflow', 'artificial-intelligence'},
    'data': {'data-engineering', 'etl', 'airflow', 'dbt', 'data-pipeline'},
    'analytics': {'data-analysis', 'data-analytics'},
    'bi': {'powerbi', 'power-bi', 'tableau', 'business-intelligence'},
    'architect': {'solution-architecture', 'software-architecture'},
    'sa': {'system-analysis', 'systems-analysis'},
    'pm': {'product-management'},
    'pa': {'product-analytics'},
    'pjm': {'project-management'},
    'erp': {'erpnext', 'enterprise-resource-planning'},
    'support': {'technical-support', 'it-support'},
    'technical-writer': {'technical-writing', 'docs-as-code'},
}


def has_stack(db: Db, user_id: str, stack: str) -> bool:
    for model in (TrainingRun, InterviewResult):
        if db.scalar(select(model.id).where(model.user_id == user_id, model.stack == stack).limit(1)) is not None:
            return True
    return latest_session(db, user_id, stack) is not None


def fetch_projects(github_id: int) -> tuple[str, list[dict]]:
    with httpx.Client(base_url=API_URL, headers=GITHUB_HEADERS, timeout=8) as client:
        identity = client.get(f'/user/{github_id}').raise_for_status().json()
        returned_id, login = github_user(identity)
        if returned_id != github_id:
            raise ValueError('Unexpected GitHub account')
        data = client.get(
            f'/users/{login}/repos', params={'type': 'owner', 'sort': 'pushed', 'direction': 'desc', 'per_page': 100},
        ).raise_for_status().json()
    if not isinstance(data, list):
        raise ValueError('Unexpected GitHub repositories response')
    projects = []
    for repo in data:
        name = repo.get('name', '')
        if (repo.get('private') is not False or repo.get('fork') is not False
                or (repo.get('owner') or {}).get('id') != github_id
                or not REPO_NAME.fullmatch(name) or name in ('.', '..')):
            continue
        topics = {topic.lower() for topic in (repo.get('topics') or [])}
        language = repo.get('language') or ''
        stacks = [stack for stack in LANGUAGES.keys() | TOPICS.keys()
                  if language.lower() in LANGUAGES.get(stack, ())
                  or stack in topics or not topics.isdisjoint(TOPICS.get(stack, ()))]
        if stacks:
            projects.append({
                'name': name, 'url': f'https://github.com/{login}/{quote(name)}',
                'description': (repo.get('description') or '')[:320],
                'language': language, 'stacks': sorted(stacks),
            })
    return login, projects


@router.get('/{stack}/github')
def stack_github_projects(stack: str, db: Db, user: CurrentUser, response: Response):
    response.headers['Cache-Control'] = 'private, no-store'
    if not has_stack(db, user.id, stack):
        raise HTTPException(404, 'Профиль по стеку ещё не создан')
    identity = db.get(GitHubIdentity, user.id)
    if identity is None:
        return {'githubLogin': None, 'projects': []}
    if identity.refreshed_at is None or now_ms() - identity.refreshed_at >= CACHE_TTL_MS:
        try:
            login, projects = fetch_projects(identity.github_id)
        except (httpx.HTTPError, ValueError, TypeError, AttributeError) as error:
            raise HTTPException(503, 'GitHub пока не отдал проекты. Попробуй ещё раз позже.') from error
        identity.login = login
        identity.projects = projects
        identity.refreshed_at = now_ms()
        db.commit()
    projects = [{key: value for key, value in project.items() if key != 'stacks'}
                for project in (identity.projects or []) if stack in project['stacks']]
    return {'githubLogin': identity.login, 'projects': projects}
