from collections import defaultdict
from typing import Annotated

from fastapi import APIRouter, Depends, Path
from sqlalchemy import BigInteger, ForeignKey, Index, JSON, String, delete, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from accounts import CurrentUser, Db, require_subscription
from database import Base
from interview_rubrics import conflict_insert


router = APIRouter(prefix='/api/skill-profiles', dependencies=[Depends(require_subscription)])


class SkillProfile(Base):
    __tablename__ = 'skill_profiles'
    __table_args__ = (
        Index('ix_skill_profile_latest', 'user_id', 'stack', 'completed_at', 'interview_id'),
    )

    interview_id: Mapped[str] = mapped_column(ForeignKey('interview_results.id', ondelete='CASCADE'), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'))
    stack: Mapped[str] = mapped_column(String(50))
    grade: Mapped[str] = mapped_column(String(15))
    completed_at: Mapped[int] = mapped_column(BigInteger)
    topics: Mapped[list[dict]] = mapped_column(JSON)


def _entries(value):
    if isinstance(value, list):
        yield from (item for item in value if isinstance(item, dict))


def _topic_name(value) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _criteria(questions: list[dict], key: str) -> list[str]:
    points = {}
    for question in questions:
        values = question.get(key)
        if not isinstance(values, list):
            continue
        for value in values:
            if isinstance(value, str) and (point := value.strip()):
                points[point[:300]] = None
                if len(points) == 8:
                    return list(points)
    return list(points)


def _topic_evidence(report: dict) -> list[dict]:
    scores = {}
    for item in _entries(report.get('topics')):
        name, score = _topic_name(item.get('name')), item.get('score')
        if name is not None and type(score) is int and 0 <= score <= 100:
            scores[name] = score
    if not scores:
        return []

    graded = defaultdict(list)
    for question in _entries(report.get('questions')):
        topic = _topic_name(question.get('topic'))
        if topic is None or not question.get('technical', True):
            continue
        if question.get('ungraded'):
            scores.setdefault(topic, None)
        else:
            graded[topic].append(question)

    return [
        {'topic': topic, 'score': score,
         'covered': _criteria(graded[topic], 'covered') if score is not None else [],
         'missing': _criteria(graded[topic], 'missing') if score is not None else []}
        for topic, score in scores.items()
    ]


def record_diagnostic_profile(db: Session, *, user_id: str, interview_id: str, stack: str, grade: str,
                              completed_at: int, report: dict, reassessed: bool = False) -> None:
    """Записывает профиль в транзакции завершения или переоценки интервью."""
    topics = _topic_evidence(report)
    if not topics:
        if reassessed:
            db.execute(delete(SkillProfile).where(SkillProfile.interview_id == interview_id,
                                                   SkillProfile.user_id == user_id))
        return
    db.flush()  # Профиль ссылается на результат интервью, добавленный в этой же транзакции.
    statement = conflict_insert(db, SkillProfile).values(
        interview_id=interview_id, user_id=user_id, stack=stack, grade=grade,
        completed_at=completed_at, topics=topics,
    )
    if reassessed:
        statement = statement.on_conflict_do_update(
            index_elements=[SkillProfile.interview_id], set_={'topics': statement.excluded.topics},
            where=SkillProfile.user_id == user_id,
        )
    else:
        statement = statement.on_conflict_do_nothing(index_elements=[SkillProfile.interview_id])
    db.execute(statement)


def load_skill_profile(db: Session, user_id: str, stack: str) -> dict | None:
    row = db.scalar(
        select(SkillProfile).where(SkillProfile.user_id == user_id, SkillProfile.stack == stack)
        .order_by(SkillProfile.completed_at.desc(), SkillProfile.interview_id.desc()).limit(1)
        .execution_options(populate_existing=True)
    )
    if row is None:
        return None

    source = {'grade': row.grade, 'interviewId': row.interview_id, 'completedAt': row.completed_at}
    return {
        'stack': row.stack, **source,
        'topics': [{**topic, **source, 'vacancyId': None, 'interviewTopic': None} for topic in row.topics],
    }


@router.get('/{stack}')
def get_skill_profile(stack: Annotated[str, Path(pattern=r'^[a-z0-9][a-z0-9-]{0,49}$')],
                      db: Db, user: CurrentUser) -> dict | None:
    return load_skill_profile(db, user.id, stack)
