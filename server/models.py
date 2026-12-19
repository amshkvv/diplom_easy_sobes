import time
import uuid
from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, Index, JSON, String, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column
from database import Base

def new_id():
    return str(uuid.uuid4())

def now_ms():
    return int(time.time() * 1000)

class User(Base):
    __tablename__ = 'users'
    __table_args__ = (CheckConstraint("role IN ('user', 'admin')", name='ck_user_role'),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    email: Mapped[str] = mapped_column(String(254), unique=True, index=True)
    login: Mapped[str] = mapped_column(String(80))
    password_hash: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(String(10), server_default='user')
    subscription_expires_at: Mapped[int | None] = mapped_column(BigInteger)
    avatar_revision: Mapped[str | None] = mapped_column(String(32))
    avatar_data: Mapped[bytes | None] = mapped_column(deferred=True)
    created_at: Mapped[int] = mapped_column(BigInteger, default=now_ms)

class UserSession(Base):
    __tablename__ = 'user_sessions'
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    expires_at: Mapped[int] = mapped_column(BigInteger)

class GitHubIdentity(Base):
    __tablename__ = 'github_identities'

    user_id: Mapped[str] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    github_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    login: Mapped[str] = mapped_column(String(80))
    projects: Mapped[list[dict] | None] = mapped_column(JSON)
    refreshed_at: Mapped[int | None] = mapped_column(BigInteger)

class Folder(Base):
    __tablename__ = 'note_folders'
    __table_args__ = (UniqueConstraint('user_id', 'source_id', name='uq_folder_source'),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    name: Mapped[str] = mapped_column(String(150))
    source_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[int] = mapped_column(BigInteger, default=now_ms)

class Note(Base):
    __tablename__ = 'notes'
    __table_args__ = (UniqueConstraint('user_id', 'source_id', name='uq_note_source'),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    folder_id: Mapped[str] = mapped_column(ForeignKey('note_folders.id', ondelete='CASCADE'), index=True)
    title: Mapped[str] = mapped_column(String(200))
    source_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    text: Mapped[str] = mapped_column(Text, default='')
    created_at: Mapped[int] = mapped_column(BigInteger, default=now_ms)
    updated_at: Mapped[int] = mapped_column(BigInteger, default=now_ms)


class Publication(Base):
    __tablename__ = 'publications'
    __table_args__ = (
        CheckConstraint("status IN ('pending', 'approved', 'rejected')", name='ck_publication_status'),
        CheckConstraint("type IN ('question', 'task')", name='ck_publication_type'),
        Index('ix_publications_status_stack', 'status', 'stack'),
        Index(
            'uq_pending_publication_note', 'note_id', unique=True,
            postgresql_where=text("status = 'pending'"),
            sqlite_where=text("status = 'pending'"),
        ),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: f'pub-{new_id()}')
    user_id: Mapped[str] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'))
    note_id: Mapped[str | None] = mapped_column(ForeignKey('notes.id', ondelete='SET NULL'), index=True)
    title: Mapped[str] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(Text)
    answer: Mapped[str] = mapped_column(Text)
    type: Mapped[str] = mapped_column(String(10))
    topic: Mapped[str] = mapped_column(String(150))
    stack: Mapped[str] = mapped_column(String(50))
    grade: Mapped[str] = mapped_column(String(15))
    company: Mapped[str] = mapped_column(String(150))
    status: Mapped[str] = mapped_column(String(10), server_default='pending')
    created_at: Mapped[int] = mapped_column(BigInteger, default=now_ms)
    reviewed_at: Mapped[int | None] = mapped_column(BigInteger)
    reviewer_id: Mapped[str | None] = mapped_column(ForeignKey('users.id', ondelete='SET NULL'))


class TrainingRun(Base):
    __tablename__ = 'training_runs'
    __table_args__ = (
        Index('ix_training_user_completed', 'user_id', 'completed_at'),
        Index('ix_training_user_vacancy_completed', 'user_id', 'vacancy_id', 'completed_at'),
    )

    user_id: Mapped[str] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    stack: Mapped[str | None] = mapped_column(String(50))
    grade: Mapped[str] = mapped_column(String(15))
    vacancy_id: Mapped[str | None] = mapped_column(ForeignKey('vacancy_analyses.id', ondelete='SET NULL'))
    vacancy_topic: Mapped[str | None] = mapped_column(String(160))
    items: Mapped[list[dict]] = mapped_column(JSON)
    completed_at: Mapped[int] = mapped_column(BigInteger, default=now_ms)


class InterviewResult(Base):
    __tablename__ = 'interview_results'
    __table_args__ = (Index('ix_interview_user_completed', 'user_id', 'completed_at'),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'))
    stack: Mapped[str] = mapped_column(String(50))
    grade: Mapped[str] = mapped_column(String(15))
    score: Mapped[int | None]
    report: Mapped[dict] = mapped_column(JSON)
    completed_at: Mapped[int] = mapped_column(BigInteger, default=now_ms)
