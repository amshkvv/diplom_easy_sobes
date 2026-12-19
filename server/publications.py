import json
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import case, select, update
from sqlalchemy.exc import IntegrityError

from accounts import CurrentUser, Db, own_note
from materials import BANK_MANIFEST, STACK_SLUGS, require_material_access
from models import Publication, User, now_ms

router = APIRouter(prefix='/api')


class Draft(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra='forbid')

    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=500_000)
    answer: str = Field(default='', max_length=500_000)
    type: Literal['question', 'task']
    topic: str = Field(min_length=1, max_length=150)
    stack: str = Field(min_length=1, max_length=50)
    grade: Literal['Intern', 'Junior', 'Middle', 'Senior', 'Principal']
    company: str = Field(default='', max_length=150)

    @field_validator('title', 'body', 'answer', 'topic', 'company')
    @classmethod
    def validate_text(cls, value: str) -> str:
        if '\x00' in value:
            raise ValueError('Текст содержит недопустимый символ')
        return value

    @field_validator('stack')
    @classmethod
    def validate_stack(cls, value: str) -> str:
        if value in STACK_SLUGS:
            return value
        catalog = json.loads(BANK_MANIFEST.read_text(encoding='utf-8'))
        if not any(item['stack'] == value for item in catalog):
            raise ValueError('Стек недоступен для публикации')
        return value


class Decision(BaseModel):
    status: Literal['approved', 'rejected']


def require_admin(user: CurrentUser) -> User:
    if user.role != 'admin':
        raise HTTPException(403, 'Проверка публикаций доступна администратору')
    return user


Admin = Annotated[User, Depends(require_admin)]


def public_view(item: Publication):
    return {
        'id': item.id, 'title': item.title, 'body': item.body, 'type': item.type,
        'topic': item.topic, 'stack': item.stack, 'grade': item.grade,
        'company': item.company, 'hasAnswer': bool(item.answer),
    }


def status_view(item: Publication):
    return {'id': item.id, 'status': item.status, 'createdAt': item.created_at}


def review_view(item: Publication):
    return {**public_view(item), **status_view(item), 'answer': item.answer}


@router.get('/notes/{note_id}/publication')
def latest_publication(note_id: str, db: Db, user: CurrentUser):
    own_note(db, user, note_id)
    item = db.scalar(
        select(Publication)
        .where(Publication.note_id == note_id, Publication.user_id == user.id)
        .order_by(Publication.created_at.desc(), Publication.id.desc())
        .limit(1)
    )
    return status_view(item) if item else None


@router.post('/notes/{note_id}/publication', status_code=201)
def submit_publication(note_id: str, draft: Draft, db: Db, user: CurrentUser):
    own_note(db, user, note_id)
    item = Publication(note_id=note_id, user_id=user.id, **draft.model_dump())
    db.add(item)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, 'У этой заметки уже есть заявка на проверке или заметка была удалена')
    return status_view(item)


def visible_publications(stack: str | None):
    from catalog import CatalogItem, PUBLICATION_TYPES

    kind = case({type_: kind for kind, type_ in PUBLICATION_TYPES.items()}, value=Publication.type)
    archived = select(CatalogItem.id).where(
        CatalogItem.id == Publication.id, CatalogItem.stack == Publication.stack,
        CatalogItem.kind == kind, CatalogItem.archived.is_(True),
    ).exists()
    query = select(Publication).where(Publication.status == 'approved', ~archived)
    if stack is not None:
        query = query.where(Publication.stack == stack)
    return query


@router.get('/publications', dependencies=[Depends(require_material_access)])
def public_list(db: Db, stack: str | None = None):
    query = visible_publications(stack)
    return [public_view(item) for item in db.scalars(query.order_by(Publication.reviewed_at.desc(), Publication.id))]


@router.get('/publications/{publication_id}', dependencies=[Depends(require_material_access)])
def public_detail(publication_id: str, db: Db, stack: str | None = None):
    query = visible_publications(stack).where(Publication.id == publication_id)
    item = db.scalar(query)
    if not item:
        raise HTTPException(404, 'Материал не найден')
    return {**public_view(item), 'answer': item.answer}


@router.get('/moderation/publications')
def moderation_list(db: Db, admin: Admin):
    query = select(Publication).order_by((Publication.status == 'pending').desc(), Publication.created_at.desc())
    return [review_view(item) for item in db.scalars(query)]


@router.patch('/moderation/publications/{publication_id}')
def review_publication(publication_id: str, decision: Decision, db: Db, admin: Admin):
    item = db.scalar(
        update(Publication)
        .where(Publication.id == publication_id, Publication.status == 'pending')
        .values(status=decision.status, reviewed_at=now_ms(), reviewer_id=admin.id)
        .returning(Publication)
    )
    if item is None:
        if db.get(Publication, publication_id) is None:
            raise HTTPException(404, 'Заявка не найдена')
        raise HTTPException(409, 'Решение по этой заявке уже принято')
    db.commit()
    return review_view(item)
