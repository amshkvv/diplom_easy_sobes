from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import BigInteger, ForeignKey, JSON, String, UniqueConstraint, delete, select, update
from sqlalchemy.orm import Mapped, mapped_column

from accounts import CurrentUser, Db, require_subscription
from database import Base
from interview_ai import assess_answer, prepare_checklist
from interview_assessment import assess
from interview_profiles import sustained_strong_answers
from interview_rubrics import GroundingError, conflict_insert
from mock_interview import (
    InterviewSession, authorized_session, prepare_assessment_rubric, question_dialogue, question_hint, report_item,
)
from mock_interview_report import build_report
from models import InterviewResult, new_id, now_ms


router = APIRouter(prefix='/api/mock-interviews', dependencies=[Depends(require_subscription)])
LEASE_MS = 10 * 60_000
BUSY = 'Переоценка уже выполняется. Попробуй чуть позже.'
STALE = 'Отчёт уже обновился. Открой последнюю версию перед переоценкой.'
NO_ANSWERS = 'Нет сохранённых ответов, которые можно оценить повторно.'


class InterviewReportVersion(Base):
    __tablename__ = 'interview_report_versions'
    __table_args__ = (UniqueConstraint('session_id', 'request_id', name='uq_interview_report_request'),)

    session_id: Mapped[str] = mapped_column(ForeignKey('interview_results.id', ondelete='CASCADE'), primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    request_id: Mapped[str | None] = mapped_column(String(36))
    created_at: Mapped[int] = mapped_column(BigInteger)
    score: Mapped[int | None]
    report: Mapped[dict] = mapped_column(JSON)


class InterviewReassessmentLease(Base):
    __tablename__ = 'interview_reassessment_leases'

    session_id: Mapped[str] = mapped_column(ForeignKey('interview_results.id', ondelete='CASCADE'), primary_key=True)
    token: Mapped[str] = mapped_column(String(36))
    expires_at: Mapped[int] = mapped_column(BigInteger)


class ReassessmentRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    requestId: UUID
    baseVersion: int = Field(strict=True, ge=1)


def completed_result(db: Db, user: CurrentUser, session_id: UUID) -> tuple[InterviewSession, InterviewResult]:
    interview = authorized_session(db, user, session_id)
    if interview.status != 'completed':
        raise HTTPException(409, 'Переоценить можно только завершённое собеседование.')
    result = db.scalar(select(InterviewResult).where(
        InterviewResult.id == interview.id, InterviewResult.user_id == user.id,
    ))
    if result is None:
        raise HTTPException(404, 'Отчёт собеседования не найден.')
    return interview, result


def version_summary(version: int, created_at: int, score: int | None) -> dict:
    return {'version': version, 'createdAt': created_at, 'score': score}


def version_detail(row: InterviewReportVersion) -> dict:
    return {**version_summary(row.version, row.created_at, row.score), 'report': row.report}


def can_reassess(answers: list[dict], messages: list[dict]) -> bool:
    answered = {entry['questionIndex'] for entry in messages if entry['role'] == 'candidate' and entry['text'].strip()}
    return any(index in answered and not answer.get('ungraded') for index, answer in enumerate(answers))


@router.get('/{session_id}/report-versions')
def list_report_versions(session_id: UUID, db: Db, user: CurrentUser):
    interview, result = completed_result(db, user, session_id)
    version = InterviewReportVersion
    rows = db.execute(select(version.version, version.created_at, version.score)
                      .where(version.session_id == interview.id).order_by(version.version.desc()))
    versions = [version_summary(*row) for row in rows] or [version_summary(1, result.completed_at, result.score)]
    return {'versions': versions, 'canReassess': can_reassess(interview.answers, interview.messages)}


@router.get('/{session_id}/report-versions/{version}')
def read_report_version(session_id: UUID, version: int, db: Db, user: CurrentUser):
    interview, result = completed_result(db, user, session_id)
    saved = db.get(InterviewReportVersion, (interview.id, version))
    if saved is not None:
        return version_detail(saved)
    if version == 1:
        return {**version_summary(1, result.completed_at, result.score), 'report': result.report}
    raise HTTPException(404, 'Версия отчёта не найдена.')


def acquire_lease(db: Db, session_id: str) -> str:
    lease = InterviewReassessmentLease
    token, now = new_id(), now_ms()
    claim = conflict_insert(db, lease).values(session_id=session_id, token=token, expires_at=now + LEASE_MS)
    claimed = db.scalar(claim.on_conflict_do_update(
        index_elements=[lease.session_id], where=lease.expires_at <= now,
        set_={'token': claim.excluded.token, 'expires_at': claim.excluded.expires_at},
    ).returning(lease.token))
    db.commit()
    if claimed is None:
        raise HTTPException(409, BUSY)
    return token


def renew_lease(db: Db, session_id: str, token: str):
    lease = InterviewReassessmentLease
    now = now_ms()
    renewed = db.execute(update(lease).where(lease.session_id == session_id, lease.token == token,
                                            lease.expires_at > now).values(expires_at=now + LEASE_MS))
    db.commit()
    if not renewed.rowcount:
        raise HTTPException(409, BUSY)


def grade_saved_answers(db: Db, interview: InterviewSession, token: str, completed_at: int) -> dict:
    settings = interview.settings
    scope = {'stack': settings['stack'], 'focus': settings.get('focus', [])}
    grade, level = settings['grade'], settings['level']
    rubric_grading = settings.get('gradingVersion') == 2
    messages = interview.messages
    experience = [entry['text'][:600] for entry in question_dialogue(messages, -1) if entry['role'] == 'candidate'][-3:]
    answers = []
    graded = False
    for index, prior in enumerate(interview.answers):
        material = interview.materials[index]
        dialogue = question_dialogue(messages, index)
        replies = [entry['text'] for entry in dialogue if entry['role'] == 'candidate' and entry['text'].strip()]
        if prior.get('ungraded') or (not replies and not prior.get('answer')):
            answers.append(prior)
            continue
        hint = question_hint(messages, index)
        if not replies:
            reason = 'В диалоге не сохранился ответ на этот вопрос.'
        else:
            renew_lease(db, interview.id, token)
            context = {**scope, 'dialogue': dialogue, 'experience': experience if index == 0 else []}
            try:
                if rubric_grading:
                    stored = prior.get('criteria', [])
                    checklist = [{k: v for k, v in item.items() if k not in ('credit', 'quote')} for item in stored]
                    checklist = checklist or material.get('rubric') or prepare_assessment_rubric(
                        db, settings['stack'], grade, material,
                    )
                    assessment = assess(material, checklist, replies, grade=grade, level=level, allow_followup=False,
                                        raised_pressure=sustained_strong_answers(answers), **context)
                else:
                    checklist = [*prior.get('covered', []), *prior.get('missing', [])]
                    checklist = checklist or prepare_checklist(material, grade, level=level, **scope)
                    assessment = assess_answer(material, checklist, replies, grade, level, False, **context)
            except GroundingError:
                reason = 'Для задания пока нет достаточных критериев. Ответ сохранён без оценки.'
            else:
                answers.append(report_item(material, replies, checklist, assessment, '', hint, len(replies) > 1))
                graded = True
                continue
        item = report_item(material, replies, [], {'matched': [], 'feedback': '', 'next': ''}, reason,
                           hint, len(replies) > 1)
        answers.append({**item, 'ungraded': True})

    if not graded:
        raise HTTPException(422, NO_ANSWERS)
    return build_report(settings, answers, interview.started_at, completed_at, total_questions=len(interview.materials))


def version_for_request(db: Db, session_id: str, request_id: str) -> InterviewReportVersion | None:
    return db.scalar(select(InterviewReportVersion).where(
        InterviewReportVersion.session_id == session_id, InterviewReportVersion.request_id == request_id,
    ))


@router.post('/{session_id}/report-versions')
def reassess_interview(session_id: UUID, data: ReassessmentRequest, db: Db, user: CurrentUser):
    interview, _ = completed_result(db, user, session_id)
    key, request_id = interview.id, str(data.requestId)
    if stored := version_for_request(db, key, request_id):
        return version_detail(stored)
    if not can_reassess(interview.answers, interview.messages):
        raise HTTPException(422, NO_ANSWERS)
    if len(interview.answers) > len(interview.materials):
        raise HTTPException(409, 'Не удалось сопоставить сохранённые задания и ответы.')

    # Запросы к модели и подготовка критериев идут без открытой транзакции записи.
    db.expunge(interview)
    db.rollback()
    token = acquire_lease(db, key)
    lease = InterviewReassessmentLease
    release = delete(lease).where(lease.session_id == key, lease.token == token)
    try:
        if stored := version_for_request(db, key, request_id):
            response = version_detail(stored)
            db.execute(release)
            db.commit()
            return response

        latest = db.scalar(select(InterviewReportVersion.version).where(InterviewReportVersion.session_id == key)
                           .order_by(InterviewReportVersion.version.desc()).limit(1))
        if data.baseVersion != (latest or 1):
            raise HTTPException(409, STALE)
        result = db.get(InterviewResult, key)
        if result is None:
            raise HTTPException(404, 'Отчёт собеседования не найден.')
        completed_at = result.completed_at
        db.rollback()
        report = grade_saved_answers(db, interview, token, completed_at)

        # Истёкший или вытесненный запуск не может опубликовать результат.
        created_at = now_ms()
        if not db.execute(release.where(lease.expires_at > created_at)).rowcount:
            raise HTTPException(409, BUSY)
        result = db.get(InterviewResult, key)
        if latest is None:
            db.add(InterviewReportVersion(session_id=key, version=1, created_at=result.completed_at,
                                          score=result.score, report=result.report))
        version = InterviewReportVersion(session_id=key, version=data.baseVersion + 1, request_id=request_id,
                                         created_at=created_at, score=report['score'], report=report)
        db.add(version)
        result.report, result.score = report, report['score']
        if interview.settings.get('mode') == 'diagnostic':
            from skill_profiles import record_diagnostic_profile

            record_diagnostic_profile(db, user_id=result.user_id, interview_id=key, stack=result.stack,
                                      grade=result.grade, completed_at=completed_at, report=report, reassessed=True)
        response = version_detail(version)
        db.commit()
        return response
    except Exception:
        db.rollback()
        db.execute(release)
        db.commit()
        raise
