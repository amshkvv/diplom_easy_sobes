"""Career sources and vacancy state owned by the candidate."""

import json
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import BigInteger, Boolean, ForeignKey, Index, Integer, JSON, LargeBinary, String, UniqueConstraint, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from database import Base
from github_projects import has_stack
from models import User, new_id, now_ms

STACK_LABELS = {
    item['slug']: item['label']
    for item in json.loads((Path(__file__).parent.parent / 'shared' / 'stacks.json').read_text())
}


class CareerSettings(Base):
    __tablename__ = 'career_settings'

    user_id: Mapped[str] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    stack: Mapped[str | None] = mapped_column(String(50))
    query: Mapped[str] = mapped_column(String(160), default='')
    alerts: Mapped[bool] = mapped_column(Boolean, default=False)
    refreshed_at: Mapped[int | None] = mapped_column(BigInteger)


class CareerSource(Base):
    __tablename__ = 'career_sources'
    __table_args__ = (Index('ix_career_source_user_stack', 'user_id', 'stack', 'created_at'),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'))
    stack: Mapped[str] = mapped_column(String(50))
    kind: Mapped[str] = mapped_column(String(16))
    title: Mapped[str] = mapped_column(String(255))
    data: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[int] = mapped_column(BigInteger, default=now_ms)


class CareerRecording(Base):
    __tablename__ = 'career_recordings'

    source_id: Mapped[str] = mapped_column(ForeignKey('career_sources.id', ondelete='CASCADE'), primary_key=True)
    content_type: Mapped[str] = mapped_column(String(50))
    content: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)


class CareerVacancy(Base):
    __tablename__ = 'career_vacancies'
    __table_args__ = (
        UniqueConstraint('user_id', 'stack', 'external_id', name='uq_career_vacancy'),
        Index('ix_career_vacancy_user_stack', 'user_id', 'stack'),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'))
    stack: Mapped[str] = mapped_column(String(50))
    external_id: Mapped[str] = mapped_column(String(32))
    data: Mapped[dict] = mapped_column(JSON)
    confidence: Mapped[int | None] = mapped_column(Integer)
    archived: Mapped[bool] = mapped_column(Boolean, default=False)
    favorite: Mapped[bool] = mapped_column(Boolean, default=False)
    notified: Mapped[bool] = mapped_column(Boolean, default=False)
    seen: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, default=now_ms)


def require_stack(db: Session, user_id: str, stack: str) -> None:
    if stack not in STACK_LABELS or not has_stack(db, user_id, stack):
        raise HTTPException(404, 'Сначала создай профиль по этому стеку')


def lock_owner(db: Session, user_id: str) -> None:
    if db.scalar(select(User.id).where(User.id == user_id).with_for_update()) is None:
        raise HTTPException(401, 'Войди в аккаунт')


def settings_view(row: CareerSettings | None):
    return {'stack': row.stack, 'query': row.query, 'alerts': row.alerts} if row else {
        'stack': None, 'query': '', 'alerts': False,
    }


def source_view(row: CareerSource, *, summary: bool = False):
    data = row.data
    if summary:
        data = {key: data[key] for key in ('skills', 'resumeId', 'url') if key in data}
        if row.kind == 'recording':
            data['analyzed'] = row.data.get('analyzed', False)
            data['confirmedSkills'] = [item['skill'] for item in row.data.get('findings', [])
                                       if item['status'] == 'confirmed' and item['verdict'] == 'confirmed']
            data['reviewedSkills'] = [{'skill': item['skill'], 'verdict': item['verdict']}
                                      for item in row.data.get('findings', []) if item['status'] == 'confirmed']
    else:
        data = {key: value for key, value in data.items() if key != 'snapshot'}
    return {
        'id': row.id, 'stack': row.stack, 'kind': row.kind, 'title': row.title,
        'createdAt': row.created_at, 'data': data,
    }


def own_source(db: Session, user_id: str, source_id: str, *, lock: bool = False) -> CareerSource:
    query = select(CareerSource).where(CareerSource.id == source_id, CareerSource.user_id == user_id)
    row = db.scalar(query.with_for_update() if lock else query)
    if row is None:
        raise HTTPException(404, 'Источник не найден')
    return row
