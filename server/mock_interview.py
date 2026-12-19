from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, Index, JSON, String, inspect, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from accounts import CurrentUser, Db, require_subscription
from activity_events import record_activity_event
from database import Base
from diagnostic_rubric import question_text
from interview_ai import INTERVIEWER_PROFILES
from interview_profiles import PROFILES, sustained_strong_answers
from interview_rubrics import GroundingError, InterviewRubric
import learner_intake
from materials import STACK_LABELS
from mock_interview_report import BLOCK_LABELS, build_report
from models import InterviewResult, new_id, now_ms
from skill_profiles import record_diagnostic_profile


router = APIRouter(prefix='/api/mock-interviews')
Grade = Literal['Intern', 'Junior', 'Middle', 'Senior', 'Principal']
Level = Literal['easy', 'standard', 'strict']
Count = Annotated[int, Field(strict=True, ge=0, le=10)]
FocusTerm = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
GRADING_VERSION = 2
EXPERIENCE_QUESTION = 'Расскажи о недавней задаче. Что в ней ты сделал сам?'
MOTIVATION_QUESTION = 'Чего ты хочешь добиться на этом собеседовании?'
ACTIVE_INTERVIEW_CONFLICT = 'У тебя уже есть собеседование с другими параметрами. Продолжи его или прерви, чтобы начать новое.'


class Counts(BaseModel):
    model_config = ConfigDict(extra='forbid')
    theory: Count
    live: Count
    review: Count


class Settings(BaseModel):
    model_config = ConfigDict(extra='forbid')
    stack: str = Field(pattern=r'^[a-z0-9][a-z0-9-]{0,49}$')
    grade: Grade
    company: str = Field(default='', max_length=180)
    counts: Counts | None = None
    timerMinutes: Literal[1, 2, 3, 5] | None = None
    focus: list[FocusTerm] = Field(default_factory=list, max_length=8)
    level: Level = 'standard'
    experience: bool = False
    topic: str | None = Field(default=None, min_length=1, max_length=120)
    vacancyId: UUID | None = None
    companySimulation: bool = Field(default=False, strict=True)
    mode: Literal['diagnostic'] | None = None

    @model_validator(mode='after')
    def validate_questions(self):
        from vacancy_direction import STACK_NAMES

        if self.mode == 'diagnostic' and (self.stack not in STACK_NAMES or self.vacancyId is not None
                                          or self.topic is not None or self.companySimulation or self.counts is not None
                                          or self.company or self.focus or self.experience):
            raise ValueError('Пробное собеседование проверяет разные темы выбранного направления.')
        if self.companySimulation and (self.vacancyId is None or self.topic is not None):
            raise ValueError('Собеседование по формату компании запускается из разбора вакансии.')
        if self.topic is not None and (self.stack not in STACK_NAMES or self.experience or self.counts is not None):
            raise ValueError('Мини-оценка по теме требует автоматического подбора вопросов по теории')
        if self.vacancyId is not None and (self.stack not in STACK_NAMES or self.experience or self.counts is not None):
            raise ValueError('Для собеседования по вакансии нужен автоматический подбор вопросов по её темам.')
        if self.counts is not None and not any(self.counts.model_dump().values()):
            raise ValueError('Выбери хотя бы один вопрос')
        return self


class Revision(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: int = Field(strict=True, ge=0)


class Turn(Revision):
    requestId: UUID
    action: Literal['answer', 'skip', 'timeout', 'hint', 'finish']
    text: str = Field(default='', max_length=20_000)
    voiceReceipt: str | None = Field(default=None, pattern=r'^[0-9]{1,16}\.[0-9a-f]{64}$')


class AnswerClock(Revision):
    action: Literal['start', 'pause']


class InterviewSession(Base):
    __tablename__ = 'interview_sessions'
    __table_args__ = (
        CheckConstraint("status IN ('active', 'completed', 'abandoned')", name='ck_interview_session_status'),
        Index('uq_active_interview_user', 'user_id', unique=True,
              postgresql_where=text("status = 'active'"), sqlite_where=text("status = 'active'")),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    status: Mapped[str] = mapped_column(String(10), default='active')
    settings: Mapped[dict] = mapped_column(JSON)
    materials: Mapped[list[dict]] = mapped_column(JSON)
    messages: Mapped[list[dict]] = mapped_column(JSON)
    answers: Mapped[list[dict]] = mapped_column(JSON, default=list)
    checklist: Mapped[list[str] | list[dict]] = mapped_column(JSON, default=list)
    processed: Mapped[list[str]] = mapped_column(JSON, default=list)
    cursor: Mapped[int] = mapped_column(default=0)
    revision: Mapped[int] = mapped_column(default=0)
    deadline_at: Mapped[int | None] = mapped_column(BigInteger)
    started_at: Mapped[int] = mapped_column(BigInteger)


def authorized_session(db: Db, user: CurrentUser, session_id: UUID | str) -> InterviewSession:
    interview = db.scalar(select(InterviewSession).where(
        InterviewSession.id == str(session_id), InterviewSession.user_id == user.id,
    ))
    if interview is None or learner_intake.obsolete_session(interview):
        raise HTTPException(404, 'Собеседование не найдено')
    if interview.settings.get('mode') != learner_intake.MODE:
        require_subscription(user)
    return interview


def active_session(db: Db, user_id: str) -> InterviewSession | None:
    return db.scalar(select(InterviewSession).where(
        InterviewSession.user_id == user_id, InterviewSession.status == 'active',
    ))


def question_hint(messages: list[dict], index: int) -> dict | None:
    return next((entry for entry in messages if entry['questionIndex'] == index and entry.get('kind') == 'hint'), None)


def answer_budget(interview: InterviewSession) -> int | None:
    settings = interview.settings
    minutes = settings.get('timerMinutes')
    if interview.status != 'active' or settings.get('introStage') or minutes is None:
        return None
    return settings.get('answerTimeMs', minutes * 60_000)


def clock_view(interview: InterviewSession) -> dict:
    deadline = interview.deadline_at
    return {'deadlineAt': deadline, 'answerTimeMs': answer_budget(interview) if deadline is None else None}


def session_view(interview: InterviewSession) -> dict:
    active = interview.status == 'active'
    settings = interview.settings
    introducing = active and bool(settings.get('introStage'))
    current = interview.materials[interview.cursor] if active and not introducing else None
    learner = settings.get('mode') == learner_intake.MODE
    current_view = None
    if current:
        current_view = {key: current[key] for key in ('id', 'kind', 'title', 'body', 'topic', 'files',
                                                    'environment', 'sectionId', 'sectionTitle', 'technical')
                        if key in current}
        if learner:
            current_view.update(question_text(current))
    return {
        'id': interview.id, 'status': interview.status, 'stack': settings['stack'],
        'grade': settings['grade'], 'level': settings['level'], 'timerMinutes': settings['timerMinutes'],
        'focus': settings.get('focus', []), 'experience': settings.get('experience', False),
        'topic': settings.get('topic'), 'vacancyId': settings.get('vacancyId'),
        **({'mode': settings['mode']} if settings.get('mode') else {}),
        **({'stageIndex': interview.cursor - settings.get('intakeStageStart', 0),
            'stageTotal': len(interview.materials) - settings.get('intakeStageStart', 0)}
           if learner else {}),
        **({'companyInterview': settings['companyInterview']} if settings.get('companyInterview') else {}),
        'interviewerName': INTERVIEWER_PROFILES[settings['level']][0],
        'phase': 'experience' if introducing else 'technical',
        'startedAt': interview.started_at, 'finishedAt': settings.get('finishedAt'),
        'canFinish': not learner and current is not None and (bool(interview.answers) or any(
            item['role'] == 'candidate' and item['questionIndex'] == interview.cursor for item in interview.messages
        )),
        'index': interview.cursor, 'total': len(interview.materials), **clock_view(interview),
        'hintUsed': current is not None and question_hint(interview.messages, interview.cursor) is not None,
        'revision': interview.revision, 'messages': interview.messages,
        'current': current_view,
        'reportStack': settings['stack'] if interview.status == 'completed' and not learner else None,
    }


def message(role: str, content: str, index: int) -> dict:
    from interview_voice import split_speech

    entry = {'id': new_id(), 'role': role, 'text': content, 'questionIndex': index, 'createdAt': now_ms()}
    if role == 'interviewer':
        entry['audioParts'] = 2 if split_speech(content)[1] else 1
    return entry


def introductory_message(settings: dict) -> str:
    name = INTERVIEWER_PROFILES[settings['level']][0]
    stack = STACK_LABELS.get(settings['stack'], settings['stack'])
    if company := settings.get('companyInterview'):
        return f'Привет, я {name}. Проведём тренировочное собеседование по формату компании {company["company"]}.'
    if settings.get('mode') == 'diagnostic':
        return f'Привет, я {name}. Пройдёмся по разным темам {stack} на уровне {settings["grade"]} и составим твой профиль навыков.'
    if settings.get('topic'):
        return f'Привет, я {name}. Проверим тему «{settings["topic"]}» по {stack} на уровне {settings["grade"]}.'
    if settings.get('vacancyId'):
        return f'Привет, я {name}. Пройдёмся по темам твоей вакансии на {stack}, уровень {settings["grade"]}.'
    stages = []
    if settings.get('experience'):
        stages.append('поговорим о твоём опыте')
    for kind, step in (
        ('theory', 'обсудим технические вопросы'),
        ('live', 'решим задачи'),
        ('review', 'посмотрим изменения в коде'),
    ):
        if settings['counts'][kind]:
            stages.append(step)
    flow = stages[0] if len(stages) == 1 else ', '.join(stages[:-1]) + ' и ' + stages[-1]
    return f'Привет, я {name}. Сегодня у нас {stack} на {settings["grade"]}. Давай {flow}.'


def question_prompt(material: dict, previous_kind: str | None = None) -> str:
    kind = material['kind']
    if kind == 'theory':
        return material['title']
    if kind == 'live':
        intro = 'Теперь небольшая задача. ' if kind != previous_kind else 'Перейдём к следующей задаче. '
        return intro + 'Посмотри условие. С чего бы ты начал?'
    intro = 'Теперь посмотрим изменения в коде. ' if kind != previous_kind else 'Давай посмотрим следующий пример. '
    return intro + 'Что в этом коде тебя настораживает?'


def staged_question_prompt(material: dict, previous: dict | None = None) -> str:
    prompt = question_prompt(material, previous['kind'] if previous else None)
    if material.get('sectionId') and material['sectionId'] != (previous or {}).get('sectionId'):
        return f'Секция «{material["sectionTitle"]}».\n\n{prompt}'
    return prompt


def pause_clock(interview: InterviewSession, at: int) -> dict:
    deadline = interview.deadline_at
    if deadline is None:
        return {}
    return {'deadline_at': None, 'settings': {**interview.settings, 'answerTimeMs': max(0, deadline - at)}}


@router.get('/current', dependencies=[Depends(require_subscription)])
def current_interview(db: Db, user: CurrentUser):
    session = active_session(db, user.id)
    return session_view(session) if session and not learner_intake.obsolete_session(session) else None


def resume_matching_interview(session: InterviewSession, data: Settings, response: Response) -> dict:
    requested = data.model_dump(mode='json')
    automatic_counts = data.counts is None
    if automatic_counts:
        del requested['counts']
    stored = session.settings
    if stored.get('automaticCounts', automatic_counts) != automatic_counts or any(
        stored.get(key, Settings.model_fields[key].get_default(call_default_factory=True)) != value
        for key, value in requested.items()
    ):
        raise HTTPException(409, ACTIVE_INTERVIEW_CONFLICT)
    response.status_code = 200
    return session_view(session)


@router.post('', status_code=201, dependencies=[Depends(require_subscription)])
def start_interview(data: Settings, response: Response, db: Db, user: CurrentUser):
    from interview_assessment import grade_slice
    from interview_ai import ensure_configured
    from interview_materials import select_materials
    from interview_rubric_batch import InvalidRubricAudit, cached_theory_rubrics
    from interview_rubrics import rubric_source
    from vacancy_preparation import company_simulation_inputs, vacancy_interview_topics

    user_id = user.id
    existing = learner_intake.retire_old_session(db, user_id)
    if existing:
        return resume_matching_interview(existing, data, response)

    from resume_store import has_interview_resume
    if not has_interview_resume(db, user):
        raise HTTPException(422, 'Добавь резюме перед собеседованием.')

    topics = vacancy_interview_topics(db, user_id, data.vacancyId, data.grade, data.stack) if data.vacancyId else ()
    if topics and data.topic is not None and data.topic not in topics:
        raise HTTPException(422, 'Этой темы нет в разборе вакансии.')
    settings = data.model_dump(mode='json')
    settings['automaticCounts'] = data.counts is None
    settings['gradingVersion'] = (GRADING_VERSION if inspect(db.connection()).has_table(InterviewRubric.__tablename__) else 1)
    if data.companySimulation:
        from company_interview_simulation import generate_simulation_materials

        assert data.vacancyId is not None
        simulation, title, requirements = company_simulation_inputs(db, user, data.vacancyId)
        ensure_configured()
        db.rollback()
        materials = generate_simulation_materials(simulation, stack=data.stack, grade=data.grade,
                                                  title=title, topics=topics, requirements=requirements)
        settings['gradingVersion'] = GRADING_VERSION
        settings['companyInterview'] = {
            'company': simulation['company'], 'source': simulation['source'],
            'sections': [{key: section[key] for key in ('id', 'title')} for section in simulation['sections']],
        }
    else:
        ensure_configured()
        checks = {}
        if settings['gradingVersion'] == 2 and (topics or data.topic is not None or data.mode == 'diagnostic'):
            cached = cached_theory_rubrics(db, data.stack)

            def cached_rubric(material):
                key, _ = rubric_source(data.stack, material)
                if key not in cached:
                    return None
                items = cached[key]
                if items is None:
                    raise GroundingError('В критериях есть замечания аудитора.')
                return grade_slice(items, data.grade)

            def prepare_rubric(material):
                try:
                    return prepare_assessment_rubric(db, data.stack, data.grade, material)
                except InvalidRubricAudit as exc:
                    raise GroundingError('Аудитор вернул некорректные критерии.') from exc
                except HTTPException as exc:
                    if exc.status_code not in (502, 503, 504):
                        raise
                    raise GroundingError('Не удалось проверить критерии вопроса.') from exc

            checks = {'cached_rubric': cached_rubric, 'prepare_rubric': prepare_rubric}
        if data.mode == 'diagnostic':
            checks['diagnostic'] = True
        materials = select_materials(db, stack=data.stack, grade=data.grade, company=data.company,
                                     counts=settings['counts'], focus=data.focus, level=data.level, topic=data.topic,
                                     vacancy_topics=topics if data.topic is None else (), **checks)
    if data.counts is None:
        settings['counts'] = {kind: sum(item['kind'] == kind for item in materials) for kind in BLOCK_LABELS}
    started_at = now_ms()
    opening = introductory_message(settings)
    if data.experience:
        settings['introStage'] = 'story'
        messages = [message('interviewer', f'{opening}\n\n{EXPERIENCE_QUESTION}', -1)]
    else:
        messages = [message('interviewer', f'{opening}\n\n{staged_question_prompt(materials[0])}', 0)]
    session = InterviewSession(
        id=new_id(), user_id=user_id, settings=settings, materials=materials, started_at=started_at,
        messages=messages, deadline_at=None,
    )
    db.add(session)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = active_session(db, user_id)
        if existing is None:
            raise
        return resume_matching_interview(existing, data, response)
    return session_view(session)


@router.get('/{session_id}')
def read_interview(session_id: UUID, db: Db, user: CurrentUser):
    return session_view(authorized_session(db, user, session_id))


@router.post('/{session_id}/answer-clock')
def update_answer_clock(session_id: UUID, data: AnswerClock, db: Db, user: CurrentUser):
    interview = authorized_session(db, user, session_id)
    if interview.status != 'active' or interview.revision != data.revision:
        raise HTTPException(409, 'Собеседование уже изменилось. Обнови текущий вопрос')
    budget = answer_budget(interview)
    if budget is None:
        return clock_view(interview)
    before = interview.deadline_at
    now = now_ms()
    if data.action == 'start' and before is None:
        changes = {'deadline_at': now + budget}
    elif data.action == 'pause' and before is not None and before > now:
        changes = pause_clock(interview, now)
    else:
        return clock_view(interview)
    db.execute(update(InterviewSession).where(
        InterviewSession.id == str(session_id), InterviewSession.user_id == user.id,
        InterviewSession.status == 'active', InterviewSession.revision == data.revision,
        InterviewSession.deadline_at == before,
    ).values(**changes))
    db.commit()
    db.expire(interview)
    updated = authorized_session(db, user, session_id)
    if updated.revision != data.revision or updated.status != 'active':
        raise HTTPException(409, 'Собеседование уже изменилось. Обнови текущий вопрос')
    return clock_view(updated)


def report_item(material: dict, replies: list[str], checklist: list[str] | list[dict], assessment: dict,
                reason: str, hint: dict | None, clarified: bool) -> dict:
    from interview_assessment import HINT_SCORE_CAP, score_assessment

    report = {
        'question': material['title'], 'topic': material['topic'] or BLOCK_LABELS[material['kind']],
        'kind': material['kind'], 'answer': '\n\n'.join(replies), 'usedHint': hint is not None, 'clarified': clarified,
        'feedback': reason or assessment['feedback'], 'next': assessment['next'],
        **({'aboveGrade': True} if material.get('aboveGrade') else {}),
        **({key: material[key] for key in ('sectionId', 'sectionTitle', 'technical')}
           if material.get('sectionId') else {}),
    }
    if 'evidence' in assessment:
        evidence = {item['id']: item for item in assessment['evidence']}
        criteria = [{**item, **evidence.get(item['id'], {'credit': 0, 'quote': ''})} for item in checklist]
        return {
            **report, 'criteria': criteria,
            'score': score_assessment(checklist, assessment['evidence'], hint_used=hint is not None),
            'covered': [item['text'] for item in criteria if item['credit'] == 1],
            'missing': [item['text'] for item in criteria if item['credit'] < 1 and not item['bonus']],
        }
    matched = set(assessment['matched'])
    raw_score = round(100 * len(matched) / len(checklist)) if checklist else 0
    return {
        **report, 'score': min(raw_score, HINT_SCORE_CAP) if hint is not None else raw_score,
        'covered': [point for i, point in enumerate(checklist, 1) if i in matched],
        'missing': [point for i, point in enumerate(checklist, 1) if i not in matched],
    }


def prepare_assessment_rubric(db: Db, stack: str, grade: str, material: dict) -> list[dict]:
    from interview_assessment import grade_slice
    from interview_rubric_batch import verify_rubric
    from interview_rubrics import get_or_create_rubric

    master = get_or_create_rubric(db, stack, material)
    verify_rubric(db, stack, material)
    checklist = grade_slice(master, grade)
    if not any(not item['bonus'] for item in checklist):
        raise GroundingError('У вопроса нет обязательных критериев для этого грейда.')
    return checklist


def question_checklist(db: Db, interview: InterviewSession, material: dict) -> list[str] | list[dict]:
    from interview_ai import prepare_checklist

    if interview.checklist:
        return interview.checklist
    if 'rubric' in material:
        return material['rubric']
    settings = interview.settings
    if settings.get('gradingVersion') == 2:
        return prepare_assessment_rubric(db, settings['stack'], settings['grade'], material)
    return prepare_checklist(material, settings['grade'], level=settings['level'],
                             stack=settings['stack'], focus=settings.get('focus', []))


def resolve_experience(interview: InterviewSession, messages: list[dict], action: str, answer: str) -> dict:
    from interview_ai import experience_reply

    if action not in ('answer', 'skip'):
        raise HTTPException(409, 'Сначала перейди к техническим вопросам.')
    settings = dict(interview.settings)
    stage = settings['introStage']
    if action == 'answer':
        messages.append(message('candidate', answer, -1))
        if stage == 'story':
            first_kind = interview.materials[0]['kind']
            topics = list(dict.fromkeys(item['topic'] for item in interview.materials
                                        if item['kind'] == first_kind and item['topic']))
            reply = experience_reply(settings['stack'], settings['grade'], settings['level'], answer, topics,
                                     focus=settings.get('focus', []), use_speaker=settings.get('gradingVersion') == 2)
            settings['experienceTopic'] = reply['topic']
            if reply['followup']:
                messages.append(message('interviewer', reply['followup'], -1))
                settings['introStage'] = 'followup'
                return {'settings': settings}
        if stage != 'motivation':
            messages.append(message('interviewer', MOTIVATION_QUESTION, -1))
            settings['introStage'] = 'motivation'
            return {'settings': settings}

    del settings['introStage']
    topic = settings.pop('experienceTopic', '')
    materials = list(interview.materials)
    if topic and not settings.get('focus'):
        for index, item in enumerate(materials):
            if item['kind'] == materials[0]['kind'] and item['topic'] == topic:
                materials.insert(0, materials.pop(index))
                break
    messages.append(message('interviewer', f'Перейдём к вопросам.\n\n{question_prompt(materials[0])}', 0))
    return {'settings': settings, 'materials': materials, 'deadline_at': None}


def resolve_intake_experience(interview: InterviewSession, messages: list[dict], action: str, answer: str) -> dict:
    if action not in ('answer', 'skip'):
        raise HTTPException(409, 'Сначала обсуди опыт или перейди к технической части.')
    settings = dict(interview.settings)
    if action == 'answer':
        messages.append(message('candidate', answer, -1))
        if settings['introStage'] == 'story' and (question := learner_intake.experience_probe(
            settings['stack'], settings.get('intakeResume') or {}, answer, settings['runtime'],
        )):
            settings['introStage'] = 'followup'
            messages.append({**message('interviewer', question, -1), 'kind': 'followup'})
            return {'settings': settings}
    replies = [entry['text'] for entry in question_dialogue(messages, -1) if entry['role'] == 'candidate']
    facts, technologies = learner_intake.summarize_experience(settings['stack'], replies, settings['runtime'])
    skills = list(dict.fromkeys([*settings['declaredTechnologies'], *technologies]))
    settings.update(intakeExperience=facts, declaredTechnologies=skills)
    del settings['introStage']
    cards = learner_intake.select_cards(settings['rubricSnapshot'], settings['grade'], skills,
                                        vacancy_ids=settings['vacancyCriterionIds'])
    messages.append(message('interviewer', learner_intake.diagnostic_prompt(cards[0]), 0))
    return {'settings': settings, 'materials': cards}


def question_dialogue(messages: list[dict], index: int) -> list[dict]:
    return [{key: item[key] for key in ('role', 'kind', 'text') if key in item}
            for item in messages if item['questionIndex'] == index]


@router.post('/{session_id}/turns')
def interview_turn(session_id: UUID, data: Turn, db: Db, user: CurrentUser):
    from interview_ai import provide_hint
    from interview_assessment import speak
    from interview_voice import voice_received_at

    interview = authorized_session(db, user, session_id)
    key = str(data.requestId)
    if key in interview.processed:
        return session_view(interview)
    if interview.status != 'active' or data.revision != interview.revision:
        raise HTTPException(409, 'Собеседование уже изменилось. Обнови текущий вопрос')
    if interview.deadline_at is None and answer_budget(interview) is not None:
        raise HTTPException(409, 'Интервьюер ещё не ждёт ответа')

    received_at = now_ms()
    answer_text = data.text.strip()
    if data.action == 'answer' and data.voiceReceipt is not None:
        received_at = voice_received_at(data.voiceReceipt, str(session_id), data.revision, answer_text, received_at)
    expired = interview.deadline_at is not None and received_at >= interview.deadline_at
    if data.action == 'timeout' and not expired:
        raise HTTPException(409, 'Время на ответ ещё не вышло')
    if data.action == 'hint' and expired:
        raise HTTPException(409, 'Время для подсказки вышло')
    if data.action == 'answer' and not answer_text:
        raise HTTPException(422, 'Введи ответ перед отправкой')

    settings = interview.settings
    learner = settings.get('mode') == learner_intake.MODE
    if learner and data.action in ('hint', 'finish'):
        raise HTTPException(409, 'По стеку нужно пройти опрос до результата.')
    idx = interview.cursor
    messages = list(interview.messages)
    user_id = user.id
    # Запрос к модели не удерживает соединение или блокировку записи.
    db.expunge(interview)
    db.rollback()
    changes = {'processed': [*interview.processed, key], 'revision': interview.revision + 1, 'messages': messages}
    if settings.get('introStage'):
        resolve_intro = resolve_intake_experience if learner else resolve_experience
        changes.update(resolve_intro(interview, messages, data.action, answer_text))
    else:
        material = interview.materials[idx]
        scope = {'stack': settings['stack'], 'focus': settings.get('focus', [])}
        hint = question_hint(messages, idx)
        dialogue = question_dialogue(messages, idx)
        replies = [entry['text'] for entry in dialogue if entry['role'] == 'candidate']
        if data.action == 'hint':
            if settings.get('companyInterview'):
                raise HTTPException(409, 'В собеседовании по формату компании подсказки отключены.')
            if hint is not None:
                raise HTTPException(409, 'Подсказка к этому вопросу уже выдана')
            try:
                checklist = question_checklist(db, interview, material)
            except GroundingError:
                raise HTTPException(422, 'Для этого задания пока нет критериев для подсказки.') from None
            if settings.get('gradingVersion') == 2:
                target = max((item for item in checklist if not item['bonus']), key=lambda item: item['weight'])
                guidance = speak(material, checklist, {'decision': 'hint', 'probe_id': target['id'], 'move': 'hint'},
                                 replies, dialogue=dialogue, grade=settings['grade'], level=settings['level'], **scope)
                if not guidance:
                    raise HTTPException(502, 'Не удалось подготовить подсказку. Попробуй ещё раз.')
            else:
                guidance = provide_hint(material, checklist, replies, settings['grade'], level=settings['level'],
                                        dialogue=dialogue, **scope)
            messages.append({**message('interviewer', guidance, idx), 'kind': 'hint'})
            changes['checklist'] = checklist
            changes.update(pause_clock(interview, received_at))
        else:
            wants_answer = data.action == 'answer' and not expired
            finish = data.action == 'finish'
            if wants_answer:
                messages.append(message('candidate', answer_text, idx))
                replies.append(answer_text)
            elif not finish:
                text = 'Время на ответ вышло.' if expired else 'Пропускаем этот вопрос.'
                messages.append(message('interviewer', text, idx))
            changes.update(resolve_turn(db, interview, messages, replies, wants_answer, expired, hint, received_at,
                                        finish=finish))

    finished_at = now_ms() if changes.get('status') == 'completed' else None
    if finished_at is not None:
        finished_settings = {**changes.get('settings', settings), 'finishedAt': finished_at}
        if learner:
            answers = [*settings.get('priorAnswers', []), *changes['answers']]
            prior_transcript = settings.get('priorTranscript', [])
            offset = 1 + max((row['questionIndex'] for row in prior_transcript), default=-1)
            transcript = [*prior_transcript, *[{**row, 'questionIndex': row['questionIndex'] + offset}
                                               for row in messages]]
            finished_settings['intakeResult'] = learner_intake.diagnostic_result(
                finished_settings, answers, transcript, finished_at, 1)
        changes['settings'] = finished_settings

    result = db.execute(update(InterviewSession).where(
        InterviewSession.id == str(session_id), InterviewSession.user_id == user_id,
        InterviewSession.status == 'active', InterviewSession.revision == data.revision,
    ).values(**changes))
    if not result.rowcount:
        db.rollback()
        latest = authorized_session(db, user, session_id)
        if key in latest.processed:
            return session_view(latest)
        raise HTTPException(409, 'Собеседование уже изменилось. Обнови текущий вопрос')

    if finished_at is not None and not learner:
        report = build_report(settings, changes['answers'], interview.started_at, finished_at,
                              total_questions=len(interview.materials))
        db.add(InterviewResult(id=str(session_id), user_id=user_id, stack=settings['stack'], grade=settings['grade'],
                               score=report['score'], report=report, completed_at=finished_at))
        record_activity_event(db, user_id=user_id, kind='interview', source_id=str(session_id), occurred_at=finished_at)
        if settings.get('mode') == 'diagnostic':
            record_diagnostic_profile(db, user_id=user_id, interview_id=str(session_id), stack=settings['stack'],
                                      grade=settings['grade'], completed_at=finished_at, report=report)
    db.commit()
    return session_view(authorized_session(db, user, session_id))


def resolve_turn(db: Db, interview: InterviewSession, messages: list[dict], replies: list[str], wants_answer: bool,
                 expired: bool, hint: dict | None, received_at: int, *, finish: bool = False) -> dict:
    from interview_ai import assess_answer
    from interview_assessment import assess, speak

    settings = interview.settings
    if settings.get('mode') == learner_intake.MODE:
        return resolve_diagnostic_turn(interview, messages, replies, wants_answer)
    idx = interview.cursor
    material = interview.materials[idx]
    if finish and not replies:
        if not interview.answers:
            raise HTTPException(409, 'Сначала обсуди хотя бы один технический вопрос.')
        return complete_interview(messages, idx, interview.answers)
    checklist = interview.checklist
    assessment = {'matched': [], 'feedback': '', 'next': '', 'followup': ''}
    might_clarify = wants_answer and len(replies) <= PROFILES[settings['level']].max_followups
    dialogue = question_dialogue(messages, idx)
    if replies:
        scope = {'stack': settings['stack'], 'focus': settings.get('focus', [])}
        experience = [entry['text'][:600] for entry in question_dialogue(messages, -1)
                      if entry['role'] == 'candidate'][-3:] if idx == 0 else []
        try:
            checklist = question_checklist(db, interview, material)
        except GroundingError:
            assessment['ungraded'] = True
        if assessment.get('ungraded'):
            assessment['feedback'] = 'Для задания пока нет достаточных критериев. Ответ сохранён без оценки.'
        elif settings.get('gradingVersion') == 2:
            context = {**scope, 'grade': settings['grade'], 'level': settings['level'], 'dialogue': dialogue,
                       'raised_pressure': sustained_strong_answers(interview.answers)}
            assessment = assess(material, checklist, replies, allow_followup=might_clarify,
                                experience=experience, **context)
            if wants_answer:
                reply = speak(material, checklist, assessment, replies, **context)
                if reply and assessment['decision'] in ('follow_up', 'hint'):
                    kind = 'hint' if assessment['decision'] == 'hint' else 'followup'
                    messages.append({**message('interviewer', reply, idx), 'kind': kind})
                    return {'checklist': checklist, **pause_clock(interview, received_at)}
                if assessment['decision'] == 'next':
                    assessment['reaction'] = reply
        else:
            assessment = assess_answer(material, checklist, replies, settings['grade'], settings['level'], might_clarify,
                                       dialogue=dialogue, experience=experience, **scope)
            assessment['matched'] = sorted({i for i in assessment['matched'] if 1 <= i <= len(checklist)})

    if might_clarify and assessment.get('followup'):
        messages.append({**message('interviewer', assessment['followup'], idx), 'kind': 'followup'})
        return {'checklist': checklist, **pause_clock(interview, received_at)}

    reason = '' if replies else ('Время вышло. Ответ не получен.' if expired else 'Вопрос пропущен.')
    clarified = len(replies) > 1
    answer = report_item(material, replies, checklist, assessment, reason, hint, clarified)
    if assessment.get('ungraded'):
        answer['ungraded'] = True
    answers = [*interview.answers, answer]
    reaction = assessment.get('reaction', '') if wants_answer else ''
    if finish or idx + 1 == len(interview.materials):
        return complete_interview(messages, idx, answers, reaction)

    prompt = staged_question_prompt(interview.materials[idx + 1], material)
    messages.append(message('interviewer', '\n\n'.join(filter(None, (reaction, prompt))), idx + 1))
    settings = dict(settings)
    settings.pop('answerTimeMs', None)
    return {'answers': answers, 'cursor': idx + 1, 'checklist': [], 'deadline_at': None, 'settings': settings}


def resolve_diagnostic_turn(interview: InterviewSession, messages: list[dict],
                            replies: list[str], wants_answer: bool) -> dict:
    from diagnostic_rubric import calculate

    cursor = interview.cursor
    settings = dict(interview.settings)
    card = interview.materials[cursor]
    followups = [row['text'] for row in question_dialogue(messages, cursor) if row.get('kind') == 'followup']
    followup_options = card.get('followUps', []) or [card.get('followup')]
    probe = next((option for option in followup_options if option and option not in followups), None)
    needs_probe = any(spec['requiresFollowup'] and spec['required'] for spec in card['rubric'])
    if wants_answer and probe and not followups and needs_probe:
        messages.append({**message('interviewer', probe, cursor), 'kind': 'followup'})
        return {}
    evaluated = learner_intake.evaluate_diagnostic(card, replies, followups, settings['runtime'])
    if wants_answer and probe and any(
        (mark['required'] and mark['score'] == 0.5) or mark['contradiction'] for mark in evaluated['criteria']
    ):
        messages.append({**message('interviewer', probe, cursor), 'kind': 'followup'})
        return {}

    answer = {'questionId': card['id'], 'cardVersion': card['version'], 'grade': card['level'],
              'replies': replies, 'followups': followups, **evaluated}
    if 'criterionIds' in card:
        answer['criterionIds'] = card['criterionIds']
    answers = [*interview.answers, answer]
    next_cursor = cursor + 1
    materials = list(interview.materials)
    if next_cursor == len(materials) and not settings.get('focusCriterionIds'):
        report = calculate(settings['rubricSnapshot'], answers, settings['declaredTechnologies'])
        next_grade = report['nextGrade']
        if report['grade'] == card['level'] and next_grade:
            materials.extend(learner_intake.select_cards(settings['rubricSnapshot'], next_grade,
                                                         settings['declaredTechnologies'], vacancy_ids=settings['vacancyCriterionIds']))
    if next_cursor == len(materials):
        return {**complete_interview(messages, cursor, answers, learner=True), 'settings': settings}
    next_card = materials[next_cursor]
    if next_card['level'] != card['level']:
        settings.update(grade=next_card['level'], intakeStageStart=next_cursor)
    messages.append(message('interviewer', learner_intake.diagnostic_prompt(next_card), next_cursor))
    return {'answers': answers, 'cursor': next_cursor, 'materials': materials, 'settings': settings}


def complete_interview(messages: list[dict], index: int, answers: list[dict], reaction: str = '',
                       *, learner: bool = False) -> dict:
    closing = ('На этом закончим. Результат и разбор ответов уже в твоём профиле.'
               if learner else 'На этом закончим. Разбор ответов найдёшь в «Обзоре».')
    messages.append(message('interviewer', '\n\n'.join(filter(None, (reaction, closing))), index))
    return {'answers': answers, 'cursor': len(answers), 'checklist': [], 'status': 'completed', 'deadline_at': None}


@router.post('/{session_id}/abandon')
def abandon_interview(session_id: UUID, data: Revision, db: Db, user: CurrentUser):
    session = authorized_session(db, user, session_id)
    if session.status == 'abandoned':
        return session_view(session)
    result = db.execute(update(InterviewSession).where(
        InterviewSession.id == str(session_id), InterviewSession.user_id == user.id,
        InterviewSession.status == 'active', InterviewSession.revision == data.revision,
    ).values(status='abandoned', revision=data.revision + 1, deadline_at=None,
             settings={**session.settings, 'finishedAt': now_ms()}))
    if not result.rowcount:
        raise HTTPException(409, 'Собеседование уже изменилось. Обнови страницу')
    db.commit()
    return session_view(authorized_session(db, user, session_id))
