import hashlib
import os
import re
import secrets
from typing import Annotated
from uuid import uuid4
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from fastapi import APIRouter, Cookie, Depends, HTTPException, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from avatar import avatar_url, normalize_avatar, read_avatar
from database import get_db
from models import Folder, GitHubIdentity, Note, User, UserSession, now_ms

router = APIRouter(prefix='/api')
hasher = PasswordHasher()
COOKIE = 'easy_sobes_session'
TTL = 30 * 24 * 60 * 60
GITHUB_EMAIL_SUFFIX = '@github-user.invalid'
Db = Annotated[Session, Depends(get_db)]

class PasswordInput(BaseModel):
    password: str = Field(min_length=8, max_length=128)


class EmailInput(BaseModel):
    email: str = Field(max_length=254)
    @field_validator('email')
    @classmethod
    def email_valid(cls, value):
        value = value.strip().lower()
        if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', value):
            raise ValueError('Укажите корректную почту')
        return value

class Credentials(EmailInput, PasswordInput):
    pass


class ProfileName(BaseModel):
    login: str = Field(min_length=1, max_length=80)
    @field_validator('login')
    @classmethod
    def login_valid(cls, value):
        value = value.strip()
        if not value:
            raise ValueError('Укажите имя')
        return value


class Registration(Credentials, ProfileName):
    pass


class FolderInput(BaseModel):
    name: str = Field(min_length=1, max_length=150)
    @field_validator('name')
    @classmethod
    def valid_name(cls, value):
        value = value.strip()
        if not value: raise ValueError('Укажите название')
        return value

class NoteInput(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    text: str = Field(default='', max_length=500_000)
    @field_validator('title')
    @classmethod
    def valid_title(cls, value):
        value = value.strip()
        if not value: raise ValueError('Укажите название')
        return value

class NewNote(NoteInput):
    folder_id: str

class ImportedFolder(FolderInput):
    id: str = Field(min_length=1, max_length=100)
    createdAt: int = Field(ge=0)

class ImportedNote(NoteInput):
    id: str = Field(min_length=1, max_length=100)
    folderId: str = Field(min_length=1, max_length=100)
    createdAt: int = Field(ge=0)
    updatedAt: int = Field(ge=0)

class ImportPayload(BaseModel):
    folders: list[ImportedFolder] = Field(max_length=1000)
    notes: list[ImportedNote] = Field(max_length=5000)

def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def password_matches(user: User, password: str) -> bool:
    try:
        return hasher.verify(user.password_hash, password)
    except (VerifyMismatchError, InvalidHashError):
        return False


def current_user(db: Db, easy_sobes_session: Annotated[str | None, Cookie()] = None) -> User:
    if not easy_sobes_session:
        raise HTTPException(401, 'Войдите в аккаунт')
    session = db.get(UserSession, digest(easy_sobes_session))
    user = db.get(User, session.user_id) if session and session.expires_at > now_ms() else None
    if not user: raise HTTPException(401, 'Войдите в аккаунт')
    return user

CurrentUser = Annotated[User, Depends(current_user)]

def has_active_subscription(user: User) -> bool:
    expires = user.subscription_expires_at
    return expires is not None and expires > now_ms()


def free_preview_enabled() -> bool:
    return os.getenv('EASY_SOBES_FREE_PREVIEW', 'true').lower() == 'true'


def has_full_access(user: User) -> bool:
    return free_preview_enabled() or has_active_subscription(user)


def require_subscription(user: CurrentUser) -> None:
    if not has_full_access(user):
        raise HTTPException(403, 'Нужна активная подписка')


def user_view(user: User, db: Session):
    github = db.get(GitHubIdentity, user.id)
    return {
        'id': user.id, 'email': None if user.email.endswith(GITHUB_EMAIL_SUFFIX) else user.email,
        'login': user.login, 'role': user.role, 'createdAt': user.created_at,
        'githubLogin': github.login if github else None,
        'avatarUrl': avatar_url(user.avatar_revision),
        'fullAccess': has_full_access(user),
        'freePreview': free_preview_enabled(),
        'subscription': {
            'active': has_active_subscription(user),
            'expiresAt': user.subscription_expires_at,
        },
    }


def folder_view(folder: Folder):
    return {'id': folder.id, 'name': folder.name, 'createdAt': folder.created_at}

def note_view(note: Note):
    return {'id': note.id, 'folderId': note.folder_id, 'title': note.title, 'text': note.text, 'createdAt': note.created_at, 'updatedAt': note.updated_at}

def start_session(response: Response, db: Session, user: User):
    token = secrets.token_urlsafe(32)
    db.add(UserSession(token_hash=digest(token), user_id=user.id, expires_at=now_ms() + TTL * 1000))
    db.commit()
    response.set_cookie(COOKIE, token, max_age=TTL, httponly=True, secure=os.getenv('SESSION_SECURE', 'false').lower() == 'true', samesite='lax', path='/')

@router.post('/auth/register', status_code=201)
def register(data: Registration, response: Response, db: Db):
    if data.email.endswith(GITHUB_EMAIL_SUFFIX):
        raise HTTPException(422, 'Укажите корректную почту')
    user = User(email=data.email, login=data.login, password_hash=hasher.hash(data.password))
    db.add(user)
    try: db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, 'Почта уже зарегистрирована')
    start_session(response, db, user)
    return user_view(user, db)

@router.post('/auth/login')
def login(data: Credentials, response: Response, db: Db):
    user = db.scalar(select(User).where(User.email == data.email).with_for_update())
    if not user or not password_matches(user, data.password):
        raise HTTPException(401, 'Неверная почта или пароль')
    start_session(response, db, user)
    return user_view(user, db)

@router.get('/auth/me')
def me(user: CurrentUser, db: Db):
    return user_view(user, db)


@router.patch('/auth/me')
def rename_profile(data: ProfileName, user: CurrentUser, db: Db):
    login = db.scalar(update(User).where(User.id == user.id).values(login=data.login).returning(User.login))
    if login is None:
        raise HTTPException(401, 'Войдите в аккаунт')
    db.commit()
    return {'login': login}


@router.delete('/auth/me', status_code=204)
def delete_account(data: PasswordInput, response: Response, user: CurrentUser, db: Db):
    if not password_matches(user, data.password):
        raise HTTPException(401, 'Неверный пароль')
    remove_account(response, db, user)

def remove_account(response: Response, db: Session, user: User):
    db.execute(delete(User).where(User.id == user.id))
    db.commit()
    response.delete_cookie(COOKIE, path='/')


@router.post('/auth/avatar')
def upload_avatar(user: CurrentUser, db: Db, data: Annotated[bytes, Depends(read_avatar)]):
    image = normalize_avatar(data)
    revision = uuid4().hex
    db.execute(update(User).where(User.id == user.id).values(avatar_revision=revision, avatar_data=image))
    db.commit()
    return {'avatarUrl': avatar_url(revision)}

@router.delete('/auth/avatar')
def remove_avatar(user: CurrentUser, db: Db):
    db.execute(update(User).where(User.id == user.id).values(avatar_revision=None, avatar_data=None))
    db.commit()
    return {'avatarUrl': None}

@router.get('/auth/avatar/{revision}')
def get_avatar(revision: str, user: CurrentUser, db: Db):
    headers = {'Cache-Control': 'private, no-store'}
    data = db.scalar(select(User.avatar_data).where(User.id == user.id, User.avatar_revision == revision))
    if data is None:
        raise HTTPException(404, 'Аватар не найден', headers=headers)
    return Response(data, media_type='image/webp', headers={**headers, 'X-Content-Type-Options': 'nosniff'})

@router.post('/auth/logout', status_code=204)
def logout(response: Response, db: Db, easy_sobes_session: Annotated[str | None, Cookie()] = None):
    if easy_sobes_session:
        db.execute(delete(UserSession).where(UserSession.token_hash == digest(easy_sobes_session)))
        db.commit()
    response.delete_cookie(COOKIE, path='/')

@router.get('/notes')
def list_notes(db: Db, user: CurrentUser):
    folders = db.scalars(select(Folder).where(Folder.user_id == user.id).order_by(Folder.created_at.desc())).all()
    notes = db.scalars(select(Note).where(Note.user_id == user.id).order_by(Note.updated_at.desc())).all()
    return {'folders': [folder_view(f) for f in folders], 'notes': [note_view(n) for n in notes]}

@router.post('/notes/import')
def import_local_notes(data: ImportPayload, db: Db, user: CurrentUser):
    known = {f.source_id: f for f in db.scalars(select(Folder).where(Folder.user_id == user.id, Folder.source_id.is_not(None))).all()}
    for source in data.folders:
        if source.id not in known:
            folder = Folder(user_id=user.id, source_id=source.id, name=source.name, created_at=source.createdAt)
            db.add(folder); db.flush(); known[source.id] = folder
    imported_ids = set(db.scalars(select(Note.source_id).where(Note.user_id == user.id, Note.source_id.is_not(None))).all())
    for source in data.notes:
        if source.folderId not in known:
            raise HTTPException(422, 'Папка заметки не найдена в импортируемых данных')
        if source.id not in imported_ids:
            db.add(Note(user_id=user.id, source_id=source.id, folder_id=known[source.folderId].id, title=source.title, text=source.text, created_at=source.createdAt, updated_at=source.updatedAt))
            imported_ids.add(source.id)
    try: db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, 'Импорт уже выполняется, повторите попытку')
    return {'ok': True}

def own_folder(db: Session, user: User, id: str):
    folder = db.scalar(select(Folder).where(Folder.id == id, Folder.user_id == user.id))
    if not folder: raise HTTPException(404, 'Папка не найдена')
    return folder

def own_note(db: Session, user: User, id: str):
    note = db.scalar(select(Note).where(Note.id == id, Note.user_id == user.id))
    if not note: raise HTTPException(404, 'Заметка не найдена')
    return note

@router.post('/notes/folders', status_code=201)
def create_folder(data: FolderInput, db: Db, user: CurrentUser):
    folder = Folder(user_id=user.id, name=data.name)
    db.add(folder); db.commit()
    return folder_view(folder)

@router.put('/notes/folders/{folder_id}')
def rename_folder(folder_id: str, data: FolderInput, db: Db, user: CurrentUser):
    folder = own_folder(db, user, folder_id); folder.name = data.name; db.commit()
    return folder_view(folder)

@router.delete('/notes/folders/{folder_id}', status_code=204)
def delete_folder(folder_id: str, db: Db, user: CurrentUser):
    folder = own_folder(db, user, folder_id)
    db.execute(delete(Note).where(Note.folder_id == folder.id, Note.user_id == user.id))
    db.delete(folder); db.commit()

@router.post('/notes', status_code=201)
def create_note(data: NewNote, db: Db, user: CurrentUser):
    own_folder(db, user, data.folder_id)
    note = Note(user_id=user.id, folder_id=data.folder_id, title=data.title, text=data.text)
    db.add(note); db.commit()
    return note_view(note)

@router.put('/notes/{note_id}')
def update_note(note_id: str, data: NoteInput, db: Db, user: CurrentUser):
    note = own_note(db, user, note_id); note.title = data.title; note.text = data.text; note.updated_at = now_ms(); db.commit()
    return note_view(note)

@router.delete('/notes/{note_id}', status_code=204)
def delete_note(note_id: str, db: Db, user: CurrentUser):
    db.delete(own_note(db, user, note_id)); db.commit()
