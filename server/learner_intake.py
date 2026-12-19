"""Technical profile sessions. A rubric snapshot belongs to its interview and its owner."""
import re
from pathlib import Path
from collections.abc import Sequence
from typing import Annotated, Literal
from uuid import UUID, NAMESPACE_URL, uuid5

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from accounts import CurrentUser, Db
from diagnostic_rubric import calculate, make_snapshot, matching_topics, question_text
from interview_llm import ask_json
from learner_question_assessment import diagnostic_runtime, evaluate_diagnostic
from materials import STACK_LABELS
from models import new_id, now_ms

router = APIRouter(prefix='/api/learner-profiles')
MODE = 'learner'
VERSION = 3
FIRST_QUESTION = (
    'Выбери один рабочий, учебный или личный проект. '
    'Расскажи, какую задачу ты сделал сам, как проверил результат и что получилось.'
)
PROMPT = Path(__file__).with_name('learner_intake_prompt.md').read_text(encoding='utf-8')
Grade = Literal['Intern', 'Junior', 'Middle', 'Senior', 'Principal']
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]


class Input(BaseModel):
    model_config = ConfigDict(extra='forbid')


class IntakeInput(Input):
    stack: str = Field(pattern=r'^[a-z0-9][a-z0-9-]{0,49}$')
    resumeId: UUID | None = None
    resumeGrade: Grade | None = None
    declaredGrade: Grade | None = None
    declaredTechnologies: list[Name] = Field(default_factory=list, max_length=40)
    targetGrade: Grade | None = None
    vacancyId: UUID | None = None


class ContinueInput(Input):
    criterionIds: list[Name] = Field(min_length=1, max_length=500)
    vacancyId: UUID | None = None
    requestId: UUID


class ReportInput(Input):
    baseVersion: int = Field(ge=1)
    requestId: UUID


class StopIntakeInput(Input):
    revision: int = Field(ge=0, strict=True)


class ExperienceProbe(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    question: str = Field(max_length=200)


class ExperienceFact(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    summary: str = Field(min_length=1, max_length=280)
    quote: str = Field(min_length=12, max_length=450)


class TechnologyFact(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)

    technology: Name
    quote: str = Field(min_length=1, max_length=450)


class ExperienceSummary(BaseModel):
    model_config = ConfigDict(extra='forbid')
    facts: list[ExperienceFact] = Field(max_length=5)
    technologies: list[TechnologyFact] = Field(default_factory=list, max_length=12)


def stated_grade(resume: dict) -> str | None:
    aliases = {'intern': 'Intern', 'стажёр': 'Intern', 'стажер': 'Intern', 'junior': 'Junior', 'джун': 'Junior',
               'middle': 'Middle', 'мидл': 'Middle', 'senior': 'Senior', 'сеньор': 'Senior',
               'синьор': 'Senior', 'principal': 'Principal'}
    for field in ('role', 'name'):
        words = re.findall(r'[^\W_]+', resume.get(field, '').casefold())
        grades = {aliases[word] for word in words if word in aliases}
        if grades:
            return grades.pop() if len(grades) == 1 else None
    return None


def resume_context(record) -> dict:
    data = record.data
    hidden = set(data.get('hidden') or [])
    return {
        'name': data.get('name', 'Резюме'),
        'role': (data.get('contacts') or {}).get('role', ''),
        'summary': str(data.get('summary') or '')[:1800] if 'summary' not in hidden else '',
        'skills': (data.get('skills') or [])[:25] if 'skills' not in hidden else [],
        'experience': [
            {**{field: job.get(field, '') for field in ('title', 'company', 'start', 'end')},
             'bullets': [bullet[:280] for bullet in (job.get('bullets') or [])[:5]]}
            for job in (data.get('experience') or [])[:4]
        ] if 'experience' not in hidden else [],
    }


def experience_probe(stack: str, resume: dict, answer: str, runtime: dict) -> str:
    result = ask_json(runtime['prompts']['interviewer']['text'], {'task': 'probe', 'stack': STACK_LABELS[stack],
                              'resume': {key: value for key, value in resume.items() if key != 'name'},
                              'candidate': answer[:4000]},
                      ExperienceProbe, 'learner-experience-probe', temperature=.3, model=runtime['models']['interviewer'])
    question = result.question
    return question if question.count('?') == 1 and question.endswith('?') and '\n' not in question else ''


def summarize_experience(stack: str, replies: list[str], runtime: dict) -> tuple[list[dict], list[str]]:
    from vacancy_preparation import mentions, normalized

    if not replies:
        return [], []
    replies = [reply[:4000] for reply in replies]
    answer = ask_json(runtime['prompts']['interviewer']['text'],
                      {'task': 'experience', 'stack': STACK_LABELS[stack], 'candidate': replies},
                      ExperienceSummary, 'learner-experience-summary', temperature=0,
                      model=runtime['models']['interviewer'])
    seen = set()
    facts = []
    for fact in answer.facts:
        if fact.quote not in seen and any(fact.quote in reply for reply in replies):
            facts.append(fact.model_dump())
            seen.add(fact.quote)
    technologies = [entry.technology for entry in answer.technologies
                    if any(entry.quote in reply for reply in replies)
                    and mentions(normalized(entry.quote), normalized(entry.technology))]
    return facts, technologies


def resume_skills(resume: dict) -> list[str]:
    from vacancy_preparation import mentions, normalized

    labels = ('Swift', 'UIKit', 'SwiftUI', 'Combine', 'RxSwift', 'async/await', 'GCD', 'OperationQueue', 'Core Data',
              'XCTest', 'Swift Testing', 'URLSession', 'Swift Package Manager', 'SPM', 'Objective-C', 'Instruments',
              'Realm', 'SQLite', 'MVVM', 'VIPER', 'Clean Swift', 'Auto Layout', 'AVFoundation', 'Core Animation')
    text = normalized(' '.join([resume.get('role', ''), resume.get('summary', ''), *resume.get('skills', []),
                               *(bullet for job in resume.get('experience', []) for bullet in job['bullets'])]))
    return [skill for skill in labels if mentions(text, normalized(skill))]



def available_stacks() -> list[str]:
    return ['ios']


def learner_sessions(user_id: str):
    from mock_interview import InterviewSession as Session

    return select(Session).where(Session.user_id == user_id, Session.settings['mode'].as_string() == MODE,
                                 Session.settings['intakeVersion'].as_integer() == VERSION)


def latest_session(db: Db, user_id: str, stack: str):
    from mock_interview import InterviewSession as Session

    return db.scalar(learner_sessions(user_id).where(Session.status == 'completed',
                     Session.settings['stack'].as_string() == stack)
                     .order_by(Session.started_at.desc(), Session.id.desc()).limit(1))


def completed_session(db: Db, user_id: str, session_id: UUID):
    from mock_interview import InterviewSession as Session

    row = db.scalar(learner_sessions(user_id).where(Session.id == str(session_id), Session.status == 'completed'))
    if row is None:
        raise HTTPException(404, 'Отчёт не найден.')
    return row


def public_result(row) -> dict:
    return {**row.settings['intakeResult'], 'interviewId': row.id}


def saved_result(db: Db, user_id: str, stack: str) -> dict:
    row = latest_session(db, user_id, stack)
    if row is None:
        raise HTTPException(404, 'Профиль по стеку ещё не создан.')
    return public_result(row)


def select_cards(snapshot: dict, grade: str, skills: list[str], criterion_ids: list[str] | None = None,
                 vacancy_ids: Sequence[str] = ()) -> list[dict]:
    selected = set(criterion_ids or [])
    claimed = set(matching_topics(snapshot, skills))
    cards = []
    for card in snapshot['cards']:
        if selected:
            rubric = [c for c in card['rubric'] if c['id'] in selected]
            if rubric:
                cards.append({**card, 'rubric': rubric, 'criterionIds': [c['id'] for c in rubric]})
        elif card['level'] == grade and (card['scope'] == 'core' or card['topicId'] in claimed):
            cards.append(card)
        elif card['level'] == grade and vacancy_ids:
            rubric = [c for c in card['rubric'] if c['id'] in vacancy_ids]
            if rubric:
                cards.append({**card, 'rubric': rubric, 'criterionIds': [c['id'] for c in rubric]})
    return sorted(cards, key=lambda card: (card['kind'] != 'theory', card['scope'] != 'core'))


def diagnostic_prompt(card: dict) -> str:
    wording = question_text(card)
    title, body = wording['title'], wording['body']
    return title + '\n\n' + body if body and body != title else title


def diagnostic_result(settings: dict, answers: list[dict], transcript: list[dict], stamp: int, version: int) -> dict:
    report = calculate(settings['rubricSnapshot'], answers, settings['declaredTechnologies'])
    return {'stack': settings['stack'], 'grade': report['grade'], 'completedAt': stamp,
            'reportVersion': version, 'diagnostic': report, 'resume': settings.get('intakeResume'),
            'resumeStatus': 'attached' if settings.get('intakeResume') else 'absent',
            'resumeGrade': settings.get('intakeResumeGrade'), 'declaredGrade': settings.get('declaredGrade'),
            'declaredTechnologies': settings['declaredTechnologies'], 'targetGrade': settings.get('targetGrade'),
            'experience': settings.get('intakeExperience', []), 'questions': answers, 'transcript': transcript,
            'vacancyId': settings.get('targetVacancyId'),
            'models': settings['runtime']['models'],
            'promptVersions': {key: obj['version'] for key, obj in settings['runtime']['prompts'].items()}}


def obsolete_session(session) -> bool:
    return session.settings.get('mode') == MODE and session.settings.get('intakeVersion') != VERSION


def retire_old_session(db, user_id):
    from mock_interview import InterviewSession as Session, active_session

    active = active_session(db, user_id)
    if active and obsolete_session(active):
        db.execute(update(Session).where(Session.id == active.id, Session.status == 'active').values(
            status='abandoned', revision=Session.revision + 1, deadline_at=None))
        db.flush()
        return None
    return active


def create_session(db, user_id, request_key, settings, cards, intro, response, session_id=None):
    from mock_interview import InterviewSession as Session, active_session, message, session_view

    def existing(row):
        if row and row.settings.get('diagnosticRequest') == request_key and row.user_id == user_id:
            response.status_code = 200
            return session_view(row)
        raise HTTPException(409, 'Сначала продолжи или прерви текущее собеседование.')

    if active := retire_old_session(db, user_id):
        return existing(active)
    if not cards:
        raise HTTPException(422, 'В рубрике нет подходящих заданий.')
    settings.update(mode=MODE, intakeVersion=VERSION, diagnosticRequest=request_key,
                    grade=cards[0]['level'], level='standard', experience=intro, timerMinutes=None, intakeStageStart=0)
    if intro:
        settings['introStage'] = 'story'
    session = Session(id=session_id or new_id(), user_id=user_id, started_at=now_ms(), deadline_at=None,
                      settings=settings, materials=cards,
                      messages=[message('interviewer', FIRST_QUESTION if intro else diagnostic_prompt(cards[0]),
                                        -1 if intro else 0)])
    db.add(session)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return existing(db.get(Session, session_id) if session_id and db.get(Session, session_id)
                        else active_session(db, user_id))
    return session_view(session)


@router.post('/interviews', status_code=201)
def start_intake(data: IntakeInput, response: Response, db: Db, user: CurrentUser) -> dict:
    from interview_ai import ensure_configured
    from resume_store import interview_ready, own_resume
    from vacancy_preparation import owned_vacancy
    from diagnostic_vacancy import match_requirements

    if data.stack not in available_stacks():
        raise HTTPException(422, 'По этому стеку ещё нет диагностической рубрики.')
    if data.resumeGrade and not data.resumeId:
        raise HTTPException(422, 'Для грейда из резюме нужен документ.')
    resume = None
    if data.resumeId:
        record = own_resume(db, user, str(data.resumeId))
        if not interview_ready(record.data):
            raise HTTPException(422, 'В резюме пока нет данных.')
        resume = resume_context(record)
    snapshot = make_snapshot(data.stack)
    vacancy = owned_vacancy(data.vacancyId, db, user, lock=False) if data.vacancyId else None
    if vacancy and vacancy.stack != data.stack:
        raise HTTPException(422, 'Вакансия относится к другому стеку.')
    vacancy_ids = []
    if vacancy:
        empty = {'diagnostic': calculate(snapshot, []), 'resume': resume}
        matches = match_requirements(empty, vacancy.requirements, vacancy.grade)
        vacancy_ids = list(dict.fromkeys(key for item in matches for key in item['criterionIds']))
    ensure_configured()
    skills = list(dict.fromkeys([*data.declaredTechnologies, *(resume or {}).get('skills', []),
                                 *resume_skills(resume or {})]))
    runtime = diagnostic_runtime()
    runtime['prompts']['interviewer'] = {'version': '1.2', 'text': PROMPT}
    stated = data.resumeGrade or stated_grade(resume or {})
    settings = {'stack': data.stack, 'rubricSnapshot': snapshot, 'runtime': runtime, 'intakeResume': resume,
                'intakeResumeGrade': stated, 'declaredGrade': data.declaredGrade or stated,
                'declaredTechnologies': skills, 'targetGrade': data.targetGrade, 'vacancyCriterionIds': vacancy_ids,
                'targetVacancyId': str(data.vacancyId) if data.vacancyId else None}
    return create_session(db, user.id, data.model_dump(mode='json'), settings,
                          select_cards(snapshot, 'Junior', skills, vacancy_ids=vacancy_ids), True, response)


@router.post('/interviews/{session_id}/stop', status_code=204)
def stop_active_interview(session_id: UUID, data: StopIntakeInput, db: Db, user: CurrentUser) -> Response:
    from mock_interview import InterviewSession as Session

    updated = db.execute(update(Session).where(Session.id == str(session_id), Session.user_id == user.id,
                         Session.status == 'active', Session.revision == data.revision)
                         .values(status='abandoned', revision=Session.revision + 1, deadline_at=None))
    if not updated.rowcount:
        raise HTTPException(409, 'Состояние собеседования изменилось. Обнови страницу.')
    db.commit()
    return Response(status_code=204)


@router.get('')
def list_profiles(db: Db, user: CurrentUser) -> dict:
    from mock_interview import active_session

    profiles = []
    for stack in available_stacks():
        row = latest_session(db, user.id, stack)
        if row:
            profiles.append({key: row.settings['intakeResult'][key] for key in ('stack', 'grade', 'completedAt')})
    ongoing = active_session(db, user.id)
    if ongoing and obsolete_session(ongoing):
        ongoing = None
    active = {'id': ongoing.id, 'stack': ongoing.settings['stack'], 'learner': ongoing.settings.get('mode') == MODE,
              'revision': ongoing.revision} if ongoing else None
    return {'profiles': profiles, 'stacks': available_stacks(), 'active': active}


@router.get('/{stack}')
def get_profile(stack: str, db: Db, user: CurrentUser) -> dict:
    return saved_result(db, user.id, stack)


@router.post('/interviews/{session_id}/continue', status_code=201)
def continue_diagnostic(session_id: UUID, data: ContinueInput, db: Db, user: CurrentUser, response: Response) -> dict:
    from mock_interview import InterviewSession as Session, session_view

    base = completed_session(db, user.id, session_id)
    stack = base.settings['stack']
    request = {**data.model_dump(mode='json'), 'sourceId': base.id}
    continuation_id = str(uuid5(NAMESPACE_URL, f'easy-sobes/continue/{user.id}/{data.requestId}'))
    existing = db.get(Session, continuation_id)
    if existing:
        if existing.user_id != user.id or existing.settings['diagnosticRequest'] != request:
            raise HTTPException(409, 'Этот запрос уже использован для другой проверки.')
        response.status_code = 200
        return session_view(existing)
    if base.id != latest_session(db, user.id, stack).id:
        raise HTTPException(409, 'Появился более новый профиль. Обнови страницу.')
    original = base.settings
    result = original['intakeResult']
    allowed = {r['id'] for r in result['diagnostic']['criteria']
               if r['status'] != 'confirmed' or r['kind'] != 'theory'}
    if data.vacancyId:
        comparison = compare_vacancy(stack, data.vacancyId, db, user)
        allowed &= {key for row in comparison['requirements'] for key in row['missingCriterionIds']}
    ids = list(dict.fromkeys(data.criterionIds))
    if not set(ids) <= allowed:
        raise HTTPException(422, 'Выбери критерии из актуального отчёта.')
    settings = {key: original[key] for key in ('stack', 'rubricSnapshot', 'declaredTechnologies', 'runtime',
                'intakeResume', 'declaredGrade', 'intakeResumeGrade', 'targetGrade')}
    settings.update(sourceInterviewId=base.id, sourceVersion=result['reportVersion'], focusCriterionIds=ids,
                    priorAnswers=result['questions'], priorTranscript=result['transcript'],
                    intakeExperience=result.get('experience', []),
                    targetVacancyId=str(data.vacancyId) if data.vacancyId else original.get('targetVacancyId'))
    cards = select_cards(settings['rubricSnapshot'], '', settings['declaredTechnologies'], ids)
    return create_session(db, user.id, request, settings, cards, False, response, continuation_id)


def version_summary(report):
    return {'version': report['reportVersion'], 'grade': report['grade'],
            'createdAt': report.get('reassessedAt', report['completedAt']),
            'rubricVersion': report['diagnostic']['rubricVersion']}


@router.get('/interviews/{session_id}/report-versions')
def versions(session_id: UUID, db: Db, user: CurrentUser):
    row = completed_session(db, user.id, session_id)
    rows = [*row.settings.get('formerReports', []), row.settings['intakeResult']]
    return {'versions': [version_summary(r) for r in reversed(rows)], 'currentVersion': rows[-1]['reportVersion']}


@router.get('/interviews/{session_id}/report-versions/{version}')
def read_version(session_id: UUID, version: int, db: Db, user: CurrentUser):
    row = completed_session(db, user.id, session_id)
    for result in [row.settings['intakeResult'], *row.settings.get('formerReports', [])]:
        if result['reportVersion'] == version:
            return {**result, 'interviewId': row.id}
    raise HTTPException(404, 'Версия не найдена.')


@router.post('/interviews/{session_id}/report-versions')
def reassess(session_id: UUID, data: ReportInput, db: Db, user: CurrentUser):
    from mock_interview import InterviewSession as Session

    row = completed_session(db, user.id, session_id)
    key = str(data.requestId)
    settings = dict(row.settings)
    old = settings['intakeResult']
    used = settings.get('assessmentRequests', {})
    if key in used:
        return read_version(session_id, used[key], db, user)
    if data.baseVersion != old['reportVersion']:
        raise HTTPException(409, 'У отчёта появилась новая версия.')
    uid, revision = user.id, row.revision
    db.rollback()
    # Only the very same question and condition can be evaluated against a revised rubric.
    snapshot = make_snapshot(settings['stack'])
    old_cards = {c['id']: c for c in settings['rubricSnapshot']['cards']}
    cards = {c['id']: c for c in snapshot['cards']}
    runtime = diagnostic_runtime()
    runtime['prompts']['interviewer'] = settings['runtime']['prompts']['interviewer']
    answers = []
    for answer in old['questions']:
        original = old_cards[answer['questionId']]
        card = cards.get(answer['questionId'])
        if not card or any(card.get(field) != original.get(field) for field in ('title', 'body', 'files')):
            raise HTTPException(422, 'Условие задания изменилось. Для новой рубрики нужна допроверка.')
        ids = answer.get('criterionIds')
        if ids:
            selected = [c for c in card['rubric'] if c['id'] in ids]
            if len(selected) != len(ids):
                raise HTTPException(422, 'Выбранные критерии изменились. Нужна допроверка.')
            card = {**card, 'rubric': selected}
        replies = answer['replies']
        wording = answer.get('questionText') or question_text(original)
        marked = evaluate_diagnostic({**card, 'candidatePrompt': wording}, replies, answer['followups'], runtime)
        if marked['reason'] == 'ungraded':
            raise HTTPException(502, 'Не удалось проверить доказательства. Сохранена прежняя версия.')
        answers.append({**answer, 'cardVersion': card['version'], 'questionText': wording, **marked})
    past_inputs = settings.get('formerRubricInputs', {})
    past_inputs[str(old['reportVersion'])] = {key: settings[key] for key in ('rubricSnapshot', 'runtime')}
    settings.update(rubricSnapshot=snapshot, runtime=runtime, formerRubricInputs=past_inputs)
    result = diagnostic_result(settings, answers, old['transcript'], old['completedAt'], data.baseVersion + 1)
    result['reassessedAt'] = now_ms()
    settings.update(intakeResult=result, formerReports=[*settings.get('formerReports', []), old],
                    assessmentRequests={**used, key: result['reportVersion']})
    updated = db.execute(update(Session).where(Session.id == str(session_id), Session.user_id == uid,
                         Session.revision == revision).values(settings=settings, revision=revision + 1))
    if not updated.rowcount:
        db.rollback()
        latest = completed_session(db, uid, session_id)
        if key in latest.settings.get('assessmentRequests', {}):
            return read_version(session_id, latest.settings['assessmentRequests'][key], db, user)
        raise HTTPException(409, 'У отчёта появилась новая версия.')
    db.commit()
    return {**result, 'interviewId': str(session_id)}

@router.get('/{stack}/vacancies')
def profile_vacancies(stack: str, db: Db, user: CurrentUser) -> list[dict]:
    from vacancy_preparation import VacancyAnalysis

    rows = db.execute(select(VacancyAnalysis.id, VacancyAnalysis.title, VacancyAnalysis.grade)
                      .where(VacancyAnalysis.user_id == user.id, VacancyAnalysis.stack == stack)
                      .order_by(VacancyAnalysis.created_at.desc(), VacancyAnalysis.id.desc()))
    return [dict(row._mapping) for row in rows]


@router.get('/{stack}/vacancies/{vacancy_id}')
def compare_vacancy(stack: str, vacancy_id: UUID, db: Db, user: CurrentUser) -> dict:
    from vacancy_preparation import owned_vacancy

    profile = saved_result(db, user.id, stack)
    row = owned_vacancy(vacancy_id, db, user, lock=False)
    if row.stack != stack:
        raise HTTPException(422, 'Вакансия относится к другому стеку.')
    from diagnostic_vacancy import match_requirements
    requirements = match_requirements(profile, row.requirements, row.grade)
    required = [item for item in requirements if item['priority'] == 'required']
    return {'id': row.id, 'title': row.title, 'grade': row.grade, 'required': len(required),
            'confirmed': sum(item['status'] == 'confirmed' for item in required), 'requirements': requirements}
