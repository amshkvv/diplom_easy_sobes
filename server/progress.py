from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import BigInteger, and_, func, select
from sqlalchemy.exc import IntegrityError

from accounts import CurrentUser, Db, has_full_access
from activity_events import ActivityEvent, record_activity_event
from career_data import CareerSource
from models import InterviewResult, Note, TrainingRun, now_ms
from training_quiz import QuizCard, VacancyQuizSnapshot, public_sources, ready_cards
from vacancy_direction import STACK_NAMES
from vacancy_preparation import vacancy_interview_topics

router = APIRouter(prefix='/api')
CALENDAR_PERIOD = 372 * 24 * 60 * 60 * 1000


class TrainingItem(BaseModel):
    model_config = ConfigDict(extra='forbid')
    kind: Literal['question', 'livecoding', 'review', 'note']
    id: str = Field(min_length=1, max_length=150)
    title: str | None = Field(default=None, min_length=1, max_length=500)
    verdict: Literal['known', 'unknown']
    outcome: Literal['correct', 'incorrect', 'skipped', 'timeout'] | None = None
    choices: list[Annotated[str, Field(min_length=1, max_length=600)]] | None = Field(default=None, max_length=4)

    @model_validator(mode='after')
    def validate_title(self):
        if (self.kind == 'note') == bool(self.title):
            raise ValueError('У личных заметок сохраняется только ссылка')
        if self.outcome and (self.outcome == 'correct') != (self.verdict == 'known'):
            raise ValueError('Результат теста должен совпадать с отметкой тренировки')
        return self


class TrainingInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    stack: str | None = Field(pattern=r'^[a-z0-9][a-z0-9-]{0,49}$')
    grade: Literal['Intern', 'Junior', 'Middle', 'Senior', 'Principal']
    items: list[TrainingItem] = Field(min_length=1, max_length=5000)
    vacancyId: UUID | None = None
    snapshotId: UUID | None = None
    topic: str | None = Field(default=None, min_length=1, max_length=160)

    @model_validator(mode='after')
    def validate_vacancy_scope(self):
        if self.topic is not None and self.vacancyId is None:
            raise ValueError('Укажи вакансию для целевой тренировки')
        if self.vacancyId is not None and self.topic is None and self.snapshotId is None:
            raise ValueError('Для общего теста по вакансии нужен снимок вопросов')
        if self.snapshotId is not None and self.vacancyId is None:
            raise ValueError('Снимок связан с тренировкой по вакансии')
        if self.vacancyId is not None and (self.stack not in STACK_NAMES or len(self.items) > 30):
            raise ValueError('Для вакансии выбери направление и до 30 вопросов')
        return self


def verify_vacancy_training(data: TrainingInput, db: Db, user_id: str,
                            snapshot: VacancyQuizSnapshot | None) -> None:
    items = {f'{item.kind}:{item.id}': item for item in data.items}
    if len(items) != len(data.items):
        raise HTTPException(422, 'Вопросы тренировки повторяются.')
    topics = vacancy_interview_topics(db, user_id, data.vacancyId, data.grade, data.stack)
    if snapshot is not None:
        if (snapshot.vacancy_id, snapshot.topic, snapshot.grade) != (str(data.vacancyId), data.topic or '', data.grade):
            raise HTTPException(422, 'Тренировка относится к другой теме, вакансии или грейду.')
        cards = {card['key']: QuizCard.model_validate({key: value for key, value in card.items() if key != 'topic'})
                 for card in snapshot.cards}
        if list(cards) != list(items):
            raise HTTPException(422, 'Отправь результаты по всем выданным вопросам в исходном порядке.')
    else:
        if data.topic not in topics:
            raise HTTPException(422, 'Этой темы нет в разборе вакансии.')
        cards = ready_cards(data.stack, public_sources(db, data.stack, set(items), topic=data.topic))
        if cards.keys() != items.keys():
            raise HTTPException(422, 'Вопросы теста изменились или не подходят к теме вакансии.')

    for key, item in items.items():
        choices = set(item.choices or [])
        if item.outcome in ('skipped', 'timeout') and not choices:
            continue
        options = cards[key].options
        correct = {option.text for option in options if option.correct}
        expected = 'correct' if choices == correct else 'incorrect'
        if not choices or not choices.issubset({option.text for option in options}) or item.outcome != expected:
            raise HTTPException(422, 'Не удалось подтвердить ответы целевой тренировки.')


@router.put('/training/runs/{run_id}', status_code=204)
def save_training(run_id: UUID, data: TrainingInput, db: Db, user: CurrentUser):
    key = (user.id, str(run_id))
    vacancy_id = str(data.vacancyId) if data.vacancyId else None
    items = [item.model_dump(exclude_none=True) for item in data.items]
    snapshot = None
    if data.snapshotId is not None:
        if data.snapshotId != run_id:
            raise HTTPException(422, 'Эти вопросы выданы для другой тренировки.')
        snapshot = db.scalar(select(VacancyQuizSnapshot).where(
            VacancyQuizSnapshot.id == key[1], VacancyQuizSnapshot.user_id == key[0],
        ).with_for_update())
    existing = db.get(TrainingRun, key)
    if existing is None:
        if data.snapshotId is not None and snapshot is None:
            raise HTTPException(404, 'Выданная тренировка не найдена.')
        if data.vacancyId is not None:
            verify_vacancy_training(data, db, user.id, snapshot)
        stored_items = items if snapshot is None or data.topic is not None else [
            {**item, 'topic': card['topic']} for item, card in zip(items, snapshot.cards, strict=True)
        ]
        completed_at = now_ms()
        db.add(TrainingRun(
            user_id=key[0], id=key[1], stack=data.stack, grade=data.grade, items=stored_items,
            vacancy_id=vacancy_id, vacancy_topic=data.topic, completed_at=completed_at,
        ))
        if snapshot is not None:
            db.delete(snapshot)
        try:
            record_activity_event(db, user_id=key[0], kind='training', source_id=key[1], occurred_at=completed_at)
            db.commit()
            return
        except IntegrityError:
            db.rollback()
            existing = db.get(TrainingRun, key)
            if existing is None:
                raise
    saved_items = [{key: value for key, value in item.items() if key != 'topic'} for item in existing.items]
    if (existing.stack, existing.grade, existing.vacancy_id, existing.vacancy_topic, saved_items) != (
        data.stack, data.grade, vacancy_id, data.topic, items,
    ):
        raise HTTPException(409, 'Эта тренировка уже сохранена')


def interview_summary(result: InterviewResult, paid: bool):
    return {
        'id': result.id, 'stack': result.stack, 'grade': result.grade,
        'completedAt': result.completed_at,
        'score': result.score if paid else None,
        'topics': result.report.get('topics', []) if paid else [],
    }


@router.get('/progress')
def get_progress(db: Db, user: CurrentUser):
    from learner_intake import MODE
    from mock_interview import InterviewSession

    paid = has_full_access(user)
    user_runs = TrainingRun.user_id == user.id
    recent = db.scalars(
        select(TrainingRun).where(user_runs).order_by(TrainingRun.completed_at.desc(), TrainingRun.id).limit(10)
    ).all()
    counts = dict(db.execute(
        select(TrainingRun.stack, func.count()).where(user_runs).group_by(TrainingRun.stack)
    ).all())
    interviews = db.scalars(
        select(InterviewResult).where(InterviewResult.user_id == user.id)
        .order_by(InterviewResult.completed_at, InterviewResult.id)
    ).all()
    from_date = now_ms() - CALENDAR_PERIOD
    user_events = ActivityEvent.user_id == user.id
    recorded_source = select(ActivityEvent.source_id).where(user_events)
    recorded_training = recorded_source.where(
        ActivityEvent.kind == 'training', ActivityEvent.source_id == TrainingRun.id,
    )
    recorded_interview = recorded_source.where(
        ActivityEvent.kind == 'interview', ActivityEvent.source_id == InterviewResult.id,
    )
    screening_date = InterviewSession.settings['intakeResult']['completedAt'].as_string().cast(BigInteger)
    recorded_screening = recorded_source.where(
        ActivityEvent.kind == 'interview', ActivityEvent.source_id == InterviewSession.id,
    )
    # Завершённые скрининги и вложения хранятся отдельно от тренировок и обычных интервью.
    activity = db.scalars(
        select(ActivityEvent.occurred_at).where(user_events, ActivityEvent.occurred_at >= from_date)
        .union_all(
            select(TrainingRun.completed_at).where(
                user_runs, TrainingRun.completed_at >= from_date, ~recorded_training.exists(),
            ),
            select(InterviewResult.completed_at).where(
                InterviewResult.user_id == user.id, InterviewResult.completed_at >= from_date,
                ~recorded_interview.exists(),
            ),
            select(screening_date).where(
                InterviewSession.user_id == user.id, InterviewSession.status == 'completed',
                InterviewSession.settings['mode'].as_string() == MODE, screening_date >= from_date,
                ~recorded_screening.exists(),
            ),
            select(CareerSource.created_at).where(CareerSource.user_id == user.id, CareerSource.created_at >= from_date),
        ).order_by('occurred_at')
    ).all()

    note_ids = {item['id'] for run in recent for item in run.items if item['kind'] == 'note'}
    notes = {}
    if note_ids:
        notes = {
            note.id: note for note in db.scalars(
                select(Note).where(Note.user_id == user.id, Note.id.in_(note_ids))
            )
        }

    def training_item(item: dict):
        if item['kind'] != 'note':
            return item
        note = notes.get(item['id'])
        return {**item, 'title': note.title if note else 'Удалённая заметка', 'folderId': note.folder_id if note else None}

    return {
        'trainingCount': sum(counts.values()),
        'trainingCounts': {stack: count for stack, count in counts.items() if stack is not None},
        'activity': activity,
        'interviews': [interview_summary(row, paid) for row in interviews],
        'trainings': [
            {
                'id': run.id, 'stack': run.stack, 'grade': run.grade, 'completedAt': run.completed_at,
                'known': sum(item['verdict'] == 'known' for item in run.items),
                'items': [training_item(item) for item in run.items],
            }
            for run in recent
        ],
    }


@router.get('/progress/interviews/{stack}')
def get_stack_report(stack: str, db: Db, user: CurrentUser):
    from mock_interview import InterviewSession

    owned = InterviewResult.user_id == user.id
    in_stack = InterviewResult.stack == stack
    if not has_full_access(user):
        exists = db.scalar(select(InterviewResult.id).where(owned, in_stack).limit(1)) is not None
        return {'locked': exists, 'reports': []}
    results = db.execute(
        select(InterviewResult, InterviewSession.id).outerjoin(InterviewSession, and_(
            InterviewSession.id == InterviewResult.id, InterviewSession.user_id == InterviewResult.user_id,
            InterviewSession.status == 'completed',
        )).where(owned, in_stack).order_by(InterviewResult.completed_at, InterviewResult.id)
    )
    return {'locked': False, 'reports': [
        {**row.report, **interview_summary(row, True), 'sessionId': session_id} for row, session_id in results
    ]}
