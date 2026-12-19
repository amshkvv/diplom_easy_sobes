from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import BigInteger, ForeignKey, Index, JSON, String, Text, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from accounts import CurrentUser, Db, require_subscription
from database import Base
from interview_assessment import assess
from interview_materials import _candidates, _reference, _snapshot
from interview_rubric_batch import InvalidRubricAudit
from interview_rubrics import GroundingError
from mock_interview import prepare_assessment_rubric, report_item
from models import now_ms


router = APIRouter(prefix='/api/code-review-attempts', dependencies=[Depends(require_subscription)])
GRADES = {'Легко': 'Junior', 'Средне': 'Middle', 'Сложно': 'Senior'}


class CodeReviewAttempt(Base):
    __tablename__ = 'code_review_attempts'
    __table_args__ = (Index('ix_code_review_owner_task', 'user_id', 'stack', 'slug', 'completed_at'),)

    user_id: Mapped[str] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    stack: Mapped[str] = mapped_column(String(50))
    slug: Mapped[str] = mapped_column(String(160))
    text: Mapped[str] = mapped_column(Text)
    report: Mapped[dict] = mapped_column(JSON)
    completed_at: Mapped[int] = mapped_column(BigInteger)


class ReviewSubmission(BaseModel):
    model_config = ConfigDict(extra='forbid')

    id: UUID
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=16_000)]


def attempt_view(attempt: CodeReviewAttempt) -> dict:
    return {'id': attempt.id, 'text': attempt.text, 'completedAt': attempt.completed_at,
            **{key: attempt.report[key] for key in ('score', 'feedback', 'next', 'criteria')}}


def replay(attempt: CodeReviewAttempt, response: Response, stack: str, slug: str, text: str) -> dict:
    if (attempt.stack, attempt.slug, attempt.text) != (stack, slug, text):
        raise HTTPException(409, 'Эта попытка уже сохранена с другими замечаниями.')
    response.status_code = 200
    return attempt_view(attempt)


@router.get('/{stack}/{slug}')
def list_attempts(stack: str, slug: str, response: Response, db: Db, user: CurrentUser) -> dict:
    response.headers['Cache-Control'] = 'private, no-store'
    attempts = db.scalars(select(CodeReviewAttempt).where(
        CodeReviewAttempt.user_id == user.id, CodeReviewAttempt.stack == stack, CodeReviewAttempt.slug == slug,
    ).order_by(CodeReviewAttempt.completed_at.desc(), CodeReviewAttempt.id.desc()).limit(30))
    return {'items': [attempt_view(attempt) for attempt in attempts]}


@router.post('/{stack}/{slug}', status_code=201)
def submit_attempt(stack: str, slug: str, data: ReviewSubmission, response: Response, db: Db, user: CurrentUser) -> dict:
    response.headers['Cache-Control'] = 'private, no-store'
    owner_id = user.id
    key = (owner_id, str(data.id))
    if existing := db.get(CodeReviewAttempt, key):
        return replay(existing, response, stack, slug, data.text)

    candidate = _candidates(db, stack, {'review'})['review'].get(slug)
    material = _snapshot('review', slug, candidate) if candidate else None
    if material is None:
        raise HTTPException(404, 'Задача на код-ревью не найдена.')
    material['reference'] = _reference(stack, slug, candidate, {})
    grade = GRADES.get(candidate.data.get('difficulty'), 'Middle')
    db.rollback()
    try:
        criteria = prepare_assessment_rubric(db, stack, grade, material)
    except GroundingError:
        raise HTTPException(422, 'Для этой задачи пока нет проверенных критериев оценки.') from None
    except InvalidRubricAudit:
        raise HTTPException(502, 'Не удалось проверить критерии задачи. Попробуй ещё раз.') from None
    db.rollback()

    history = [data.text]
    assessment = assess(material, criteria, history, dialogue=[{'role': 'candidate', 'text': data.text}],
                        stack=stack, grade=grade, level='standard', allow_followup=False, review_notes=True)
    report = report_item(material, history, criteria, assessment, '', None, False)
    require_subscription(user)
    attempt = CodeReviewAttempt(user_id=owner_id, id=key[1], stack=stack, slug=slug, text=data.text,
                                report=report, completed_at=now_ms())
    db.add(attempt)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        if existing := db.get(CodeReviewAttempt, key):
            return replay(existing, response, stack, slug, data.text)
        raise
    return attempt_view(attempt)
