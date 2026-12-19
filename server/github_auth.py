import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from typing import Annotated, Literal
from urllib.parse import unquote, urlencode, urlsplit

import httpx
from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from accounts import COOKIE, GITHUB_EMAIL_SUFFIX, Db, current_user, digest, hasher, remove_account, start_session
from materials import STACK_LABELS
from models import GitHubIdentity, User

router = APIRouter(prefix='/api/auth/github')
AUTH_URL = 'https://github.com/login/oauth'
API_URL = 'https://api.github.com'
CALLBACK = '/api/auth/github/callback'
STATE_COOKIE = 'easy_sobes_github_state'
STATE_TTL = 600
LOGIN_PATTERN = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]{0,79}')
GITHUB_HEADERS = {'Accept': 'application/vnd.github+json', 'User-Agent': 'easy-sobes'}


def settings() -> tuple[str, str, str] | None:
    client_id = os.getenv('GITHUB_CLIENT_ID', '')
    secret = os.getenv('GITHUB_CLIENT_SECRET', '')
    uri = os.getenv('GITHUB_REDIRECT_URI', '')
    try:
        parsed = urlsplit(uri)
    except ValueError:
        return None
    valid_scheme = parsed.scheme == 'https' or (
        parsed.scheme == 'http' and parsed.hostname in ('localhost', '127.0.0.1', '::1')
    )
    if (client_id and secret and valid_scheme and parsed.hostname and not parsed.username
            and parsed.path == CALLBACK and not parsed.query and not parsed.fragment):
        return client_id, secret, uri
    return None


def destination(value: str) -> str:
    decoded = unquote(value)
    if (not value.startswith('/') or decoded.startswith('//') or '\\' in decoded
            or any(ord(char) < 32 or ord(char) == 127 for char in decoded) or len(value) > 1024):
        return '/profile'
    return value


def b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode().rstrip('=')


def signature(payload: str, secret: str) -> str:
    return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


def read_state(request: Request, nonce: str, secret: str) -> dict | None:
    cookie = request.cookies.get(STATE_COOKIE, '')
    payload, _, signed = cookie.partition('.')
    if not signed or not hmac.compare_digest(signature(payload, secret).encode(), signed.encode()):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
        if data['expires'] >= time.time() and hmac.compare_digest(data['nonce'].encode(), nonce.encode()):
            return data
    except (ValueError, KeyError, TypeError):
        pass
    return None


def redirect(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=303, headers={'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'})


def account_destination(flow: dict, **params: str) -> str:
    stack = flow.get('career_stack')
    if flow.get('intent') == 'link' and stack in STACK_LABELS:
        return '/profile?' + urlencode({'view': 'career', 'stack': stack, 'tab': 'experience', **params})
    return '/account' + (f'?{urlencode(params)}' if params else '')


def failure(reason: str, flow: dict | None = None) -> RedirectResponse:
    flow = flow or {}
    if flow.get('intent') in ('link', 'delete'):
        return redirect(account_destination(flow, githubError=reason))
    params = {'githubError': reason}
    if flow.get('register'):
        params['register'] = '1'
    if flow.get('next') and flow['next'] != '/profile':
        params['next'] = flow['next']
    return redirect(f'/auth?{urlencode(params)}')


def authorize(config: tuple[str, str, str] | None, flow: dict) -> RedirectResponse:
    if config is None:
        return failure('unavailable', flow)
    client_id, secret, uri = config
    verifier = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    payload = b64(json.dumps({**flow, 'verifier': verifier, 'nonce': nonce,
                              'expires': int(time.time()) + STATE_TTL}).encode())
    params = {
        'client_id': client_id, 'redirect_uri': uri, 'scope': '',
        'state': nonce, 'code_challenge': b64(hashlib.sha256(verifier.encode()).digest()),
        'code_challenge_method': 'S256',
    }
    if flow['intent'] != 'login':
        params['prompt'] = 'select_account'
    response = redirect(f'{AUTH_URL}/authorize?{urlencode(params)}')
    response.set_cookie(STATE_COOKIE, f'{payload}.{signature(payload, secret)}', max_age=STATE_TTL,
                        httponly=True, secure=uri.startswith('https:'), samesite='lax', path=CALLBACK)
    return response


@router.get('/start')
def begin_login(next: str = '/profile', register: bool = False):
    return authorize(settings(), {'intent': 'login', 'next': destination(next), 'register': register})


@router.post('/start')
def begin_account_action(request: Request, db: Db, intent: Annotated[Literal['link', 'delete'], Form()],
                         career_stack: Annotated[str | None, Form()] = None):
    session = request.cookies.get(COOKIE)
    user = current_user(db, session)
    config = settings()
    flow = {'intent': intent, 'owner': user.id, 'session': digest(session)}
    if intent == 'link' and career_stack in STACK_LABELS:
        flow['career_stack'] = career_stack
    if config is not None:
        callback = urlsplit(config[2])
        if request.headers.get('origin') != f'{callback.scheme}://{callback.netloc}':
            raise HTTPException(403, 'Открой easy-sobes, чтобы продолжить')
    return authorize(config, flow)


def github_user(data: dict) -> tuple[int, str]:
    github_id, login = data.get('id'), data.get('login')
    if type(github_id) is not int or not 0 < github_id < 2**63 or not isinstance(login, str) or not LOGIN_PATTERN.fullmatch(login):
        raise ValueError('Invalid GitHub account')
    return github_id, login


def exchange_identity(config: tuple[str, str, str], code: str, verifier: str) -> tuple[int, str]:
    client_id, secret, uri = config
    with httpx.Client(timeout=8) as client:
        token = client.post(
            f'{AUTH_URL}/access_token', headers={'Accept': 'application/json'},
            data={'client_id': client_id, 'client_secret': secret, 'redirect_uri': uri,
                  'code': code, 'code_verifier': verifier},
        ).raise_for_status().json().get('access_token')
        if not token:
            raise ValueError('GitHub did not issue an access token')
        data = client.get(f'{API_URL}/user', headers={**GITHUB_HEADERS, 'Authorization': f'Bearer {token}'})
        return github_user(data.raise_for_status().json())


def find_identity(db: Db, github_id: int) -> GitHubIdentity | None:
    return db.scalar(select(GitHubIdentity).where(GitHubIdentity.github_id == github_id))


def complete_login(db: Db, flow: dict, github_id: int, login: str) -> RedirectResponse:
    identity = find_identity(db, github_id)
    created = identity is None
    if created:
        user = User(email=f'github-{github_id}{GITHUB_EMAIL_SUFFIX}', login=login,
                    password_hash=hasher.hash(secrets.token_urlsafe(32)))
        try:
            db.add(user)
            db.flush()
            identity = GitHubIdentity(user_id=user.id, github_id=github_id, login=login)
            db.add(identity)
            db.flush()
        except IntegrityError:
            db.rollback()
            identity = find_identity(db, github_id)
            if identity is None:
                return failure('conflict', flow)
            created = False
    user = db.get(User, identity.user_id)
    if user is None:
        return failure('conflict', flow)
    if identity.login != login:
        identity.login = login
        identity.refreshed_at = None
    target = '/start' if created and flow['next'] == '/profile' else flow['next']
    if user.role == 'admin' and not target.startswith('/admin'):
        target = '/admin'
    response = redirect(target)
    start_session(response, db, user)
    return response


def complete_account_action(request: Request, db: Db, flow: dict, github_id: int, login: str) -> RedirectResponse:
    session = request.cookies.get(COOKIE)
    if not session or not hmac.compare_digest(digest(session), flow['session']):
        return failure('session', flow)
    try:
        user = current_user(db, session)
    except HTTPException:
        return failure('session', flow)
    if user.id != flow['owner']:
        return failure('session', flow)
    identity = db.get(GitHubIdentity, user.id)
    if flow['intent'] == 'delete':
        if identity is None or identity.github_id != github_id:
            return failure('differentAccount', flow)
        response = redirect('/')
        remove_account(response, db, user)
        return response
    if identity and identity.github_id != github_id:
        return failure('differentAccount', flow)
    if identity is None:
        db.add(GitHubIdentity(user_id=user.id, github_id=github_id, login=login))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        identity = db.get(GitHubIdentity, user.id)
        if identity is None or identity.github_id != github_id:
            return failure('conflict', flow)
    params = {'source': 'github'} if flow.get('career_stack') else {}
    return redirect(account_destination(flow, **params))


def finish(request: Request, db: Db, state: str, code: str, error: str) -> RedirectResponse:
    config = settings()
    if config is None:
        return failure('unavailable')
    flow = read_state(request, state, config[1])
    if flow is None:
        return failure('expired')
    if error or not code:
        return failure('cancelled', flow)
    try:
        github_id, login = exchange_identity(config, code, flow['verifier'])
    except (httpx.HTTPError, ValueError, AttributeError):
        return failure('provider', flow)
    if flow['intent'] == 'login':
        return complete_login(db, flow, github_id, login)
    return complete_account_action(request, db, flow, github_id, login)


@router.get('/callback')
def callback(request: Request, db: Db, state: str = '', code: str = '', error: str = ''):
    response = finish(request, db, state, code, error)
    response.delete_cookie(STATE_COOKIE, path=CALLBACK)
    return response
