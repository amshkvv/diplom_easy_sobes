"""Документы резюме и снимки ATS-проверок принадлежат аккаунту."""
from datetime import datetime, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import JSON, BigInteger, ForeignKey, Index, String, UniqueConstraint, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from accounts import CurrentUser, Db, has_full_access
from database import Base
from models import User, new_id, now_ms

router = APIRouter(prefix='/api/resumes')
FREE_CHECKS = 2
Section = Literal['summary', 'experience', 'skills', 'education', 'languages']
Source = Literal['pdf', 'hh', 'form', 'local']
ORDER: tuple[Section, ...] = ('summary', 'experience', 'skills', 'education', 'languages')
Short = Annotated[str, Field(max_length=400)]
Long = Annotated[str, Field(max_length=30_000)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Date = Annotated[str, Field(pattern=r'^(\d{4}-\d{2}-\d{2})?$')]


class ResumeRecord(Base):
    __tablename__ = 'resume_records'
    __table_args__ = (
        UniqueConstraint('user_id', 'legacy_id', name='uq_resume_user_legacy'),
        Index('ix_resume_user_created', 'user_id', 'created_at'),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'))
    legacy_id: Mapped[str | None] = mapped_column(String(100))
    data: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[int] = mapped_column(BigInteger, default=now_ms)


class ResumeAssessment(Base):
    __tablename__ = 'resume_assessments'
    __table_args__ = (
        Index('ix_resume_assessment_date', 'resume_id', 'checked_at'),
        Index('ix_resume_quota_date', 'user_id', 'checked_at'),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'))
    resume_id: Mapped[str | None] = mapped_column(ForeignKey('resume_records.id', ondelete='SET NULL'))
    snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    checked_at: Mapped[int] = mapped_column(BigInteger, default=now_ms)


class Contacts(BaseModel):
    name: Short = ''
    role: Short = ''
    email: Short = ''
    phone: Short = ''
    city: Short = ''
    links: list[Short] = Field(default_factory=list, max_length=30)


class Job(BaseModel):
    title: Short = ''
    company: Short = ''
    start: Date = ''
    end: Date = ''
    bullets: list[Long] = Field(default_factory=list, max_length=80)


class Study(BaseModel):
    school: Short = ''
    level: Short = ''
    specialty: Short = ''
    start: Date = ''
    end: Date = ''


class Language(BaseModel):
    name: Short = ''
    level: Short = ''


class FileTraits(BaseModel):
    fileName: str = Field(default='Резюме', max_length=255)
    pages: int = Field(default=1, ge=1, le=100)
    hasTextLayer: bool = True
    textPages: int | None = Field(default=None, ge=0, le=100)
    sizeBytes: int | None = Field(default=None, ge=0)
    layoutVerified: bool | None = None
    layoutRisk: bool | None = None
    columns: int = Field(default=1, ge=1, le=12)
    tables: int = Field(default=0, ge=0)
    textInImages: int = Field(default=0, ge=0)
    headerFooterText: list[Short] = Field(default_factory=list, max_length=60)


class ResumeName(BaseModel):
    name: Name


class ResumeDraft(ResumeName):
    model_config = ConfigDict(extra='ignore')
    contacts: Contacts = Field(default_factory=Contacts)
    summary: Long = ''
    experience: list[Job] = Field(default_factory=list, max_length=60)
    skills: list[Short] = Field(default_factory=list, max_length=200)
    education: list[Study] = Field(default_factory=list, max_length=60)
    languages: list[Language] = Field(default_factory=list, max_length=30)
    file: FileTraits = Field(default_factory=FileTraits)
    order: list[Section] = Field(default_factory=lambda: list(ORDER), max_length=5)
    hidden: list[Section] = Field(default_factory=list, max_length=5)
    vacancy: Long = ''
    source: Source = 'form'
    legacyId: Annotated[str | None, Field(max_length=100)] = None


def content(draft: ResumeDraft) -> dict:
    if len(draft.model_dump_json().encode('utf-8')) > 512_000:
        raise HTTPException(413, 'Резюме слишком длинное')
    data = draft.model_dump(exclude={'legacyId'})
    data['order'] = list(dict.fromkeys(draft.order))
    data['hidden'] = [kind for kind in ORDER if kind not in data['order']]
    return data


def create_record(db: Db, user: User, draft: ResumeDraft):
    legacy_id = draft.legacyId or None
    existing = select(ResumeRecord).where(ResumeRecord.user_id == user.id, ResumeRecord.legacy_id == legacy_id)
    if legacy_id and (record := db.scalar(existing)):
        return record
    record = ResumeRecord(user_id=user.id, legacy_id=legacy_id, data=content(draft))
    db.add(record)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        if legacy_id and (found := db.scalar(existing)):
            return found
        raise
    return record


def own_resume(db: Db, user: User, resume_id: str, *, lock: bool = False):
    query = select(ResumeRecord).where(ResumeRecord.user_id == user.id, ResumeRecord.id == resume_id)
    record = db.scalar(query.with_for_update() if lock else query)
    if record is None:
        raise HTTPException(404, 'Резюме не найдено')
    return record


def latest_assessment(db: Db, record: ResumeRecord):
    return db.scalar(
        select(ResumeAssessment).where(ResumeAssessment.resume_id == record.id)
        .order_by(ResumeAssessment.checked_at.desc(), ResumeAssessment.id.desc()).limit(1)
    )


def interview_ready(data: dict) -> bool:
    # Title, file metadata and a comparison vacancy can exist even in an empty draft.
    if any(str(value or '').strip() for value in (data.get('contacts') or {}).values() if isinstance(value, str)):
        return True
    hidden = set(data.get('hidden') or [])
    def has_text(value):
        if isinstance(value, str):
            return bool(value.strip())
        if isinstance(value, dict):
            return any(has_text(v) for v in value.values())
        return isinstance(value, list) and any(has_text(v) for v in value)
    return any(has_text(data.get(key)) for key in ORDER if key not in hidden) or has_text((data.get('contacts') or {}).get('links'))


def has_interview_resume(db: Db, user: User) -> bool:
    documents = db.scalars(select(ResumeRecord.data).where(ResumeRecord.user_id == user.id))
    return any(interview_ready(data) for data in documents)


def resume_view(record: ResumeRecord, assessment: ResumeAssessment | None = None):
    document = {**record.data, 'id': record.id, 'createdAt': record.created_at, 'interviewReady': interview_ready(record.data)}
    if not assessment:
        return {**document, 'analyzedAt': None, 'assessment': None}
    checked = assessment.checked_at
    snapshot = {**assessment.snapshot, 'id': record.id, 'createdAt': record.created_at, 'analyzedAt': checked}
    return {**document, 'analyzedAt': checked, 'assessment': {'checkedAt': checked, 'document': snapshot}}


def quota(db: Db, user: User, at: int):
    if has_full_access(user):
        return None
    now = datetime.fromtimestamp(at / 1000, tz=timezone.utc)
    start = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
    end = datetime(now.year + (now.month == 12), now.month % 12 + 1, 1, tzinfo=timezone.utc)
    used = db.scalar(select(func.count()).select_from(ResumeAssessment).where(
        ResumeAssessment.user_id == user.id,
        ResumeAssessment.checked_at >= int(start.timestamp() * 1000),
    ))
    return {'remaining': max(0, FREE_CHECKS - used), 'total': FREE_CHECKS, 'resetsAt': int(end.timestamp() * 1000)}


@router.get('')
def list_resumes(db: Db, user: CurrentUser):
    records = db.scalars(select(ResumeRecord).where(ResumeRecord.user_id == user.id)
                         .order_by(ResumeRecord.created_at.desc(), ResumeRecord.id)).all()
    ranked = select(
        ResumeAssessment.id,
        func.row_number().over(
            partition_by=ResumeAssessment.resume_id,
            order_by=(ResumeAssessment.checked_at.desc(), ResumeAssessment.id.desc()),
        ).label('rank'),
    ).where(ResumeAssessment.user_id == user.id, ResumeAssessment.resume_id.is_not(None)).subquery()
    checks = {
        row.resume_id: row for row in db.scalars(
            select(ResumeAssessment).join(ranked, ranked.c.id == ResumeAssessment.id).where(ranked.c.rank == 1)
        )
    }
    return {'items': [resume_view(r, checks.get(r.id)) for r in records], 'quota': quota(db, user, now_ms())}


@router.post('', status_code=201)
def create_resume(draft: ResumeDraft, db: Db, user: CurrentUser):
    record = create_record(db, user, draft)
    return resume_view(record, latest_assessment(db, record))


@router.get('/{resume_id}')
def get_resume(resume_id: str, db: Db, user: CurrentUser):
    record = own_resume(db, user, resume_id)
    return resume_view(record, latest_assessment(db, record))


@router.put('/{resume_id}')
def save_resume(resume_id: str, draft: ResumeDraft, db: Db, user: CurrentUser):
    record = own_resume(db, user, resume_id, lock=True)
    record.data = {**content(draft), 'source': record.data['source']}
    db.commit()
    return resume_view(record, latest_assessment(db, record))


@router.patch('/{resume_id}')
def rename_resume(resume_id: str, draft: ResumeName, db: Db, user: CurrentUser):
    record = own_resume(db, user, resume_id, lock=True)
    record.data = {**record.data, 'name': draft.name}
    db.commit()
    return resume_view(record, latest_assessment(db, record))


@router.delete('/{resume_id}', status_code=204)
def delete_resume(resume_id: str, db: Db, user: CurrentUser):
    record = own_resume(db, user, resume_id, lock=True)
    db.execute(update(ResumeAssessment).where(ResumeAssessment.resume_id == record.id)
               .values(resume_id=None, snapshot=None))
    db.delete(record)
    db.commit()


@router.post('/{resume_id}/check')
def check_resume(resume_id: str, draft: ResumeDraft, db: Db, user: CurrentUser):
    # Сериализуем расход лимита на пользователя, в том числе между разными документами.
    db.execute(select(User.id).where(User.id == user.id).with_for_update()).scalar_one()
    record = own_resume(db, user, resume_id, lock=True)
    data = {**content(draft), 'source': record.data['source']}
    previous = latest_assessment(db, record)
    if previous and {**previous.snapshot, 'name': data['name']} == data:
        record.data = data
        db.commit()
        return resume_view(record, previous)
    at = now_ms()
    if previous:
        at = max(at, previous.checked_at + 1)
    balance = quota(db, user, at)
    if balance is not None and balance['remaining'] == 0:
        raise HTTPException(403, 'На этот месяц использованы обе бесплатные проверки')
    record.data = data
    assessment = ResumeAssessment(user_id=user.id, resume_id=record.id, snapshot=data, checked_at=at)
    db.add(assessment)
    db.commit()
    return resume_view(record, assessment)
