"""
Доработка резюме моделью: рекомендации по непройденным проверкам ATS и конкретные правки
текста. Модель вызывается через клиент openai, адрес и ключ берутся из server/.env.

Главное правило: модель не придумывает опыт. Она переписывает только то, что уже есть
в резюме, и может опираться на навыки, которые пользователь подтвердил сам. Поэтому ответ
проверяется дважды — pydantic'ом по форме и поиском исходного текста по существу: если
original не встречается в разделе дословно, правка отбрасывается.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from openai import OpenAI
from pydantic import BaseModel, Field, ValidationError

load_dotenv(Path(__file__).parent / ".env")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("resume-ai")

BASE_URL = os.getenv("LLM_BASE_URL", "https://api.timeweb.ai/v1")
API_KEY = os.getenv("LLM_API_KEY", "")
MODEL = os.getenv("LLM_MODEL", "")
TIMEOUT = 60.0
TEMPERATURE = 0.3

@asynccontextmanager
async def lifespan(_app: FastAPI):
    task = asyncio.create_task(scan_vacancies_periodically())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


app = FastAPI(title="easy-sobes · доработка резюме", lifespan=lifespan)

@app.middleware("http")
async def private_api_cache(request, call_next):
    response = await call_next(request)
    if request.url.path.startswith('/api/'):
        response.headers['Cache-Control'] = 'private, no-store'
    return response


# фронтенд ходит через proxy Vite, но с прямым обращением с localhost тоже должно работать
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://localhost:5174", "http://localhost:5175"],
    allow_credentials=True,
    allow_methods=["POST", "GET", "PUT", "PATCH", "DELETE"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------- входные и выходные данные

class Section(BaseModel):
    """Раздел резюме как текст: kind совпадает с SectionKind на фронтенде."""

    kind: str
    label: str
    text: str = ""


class Problem(BaseModel):
    """Непройденная проверка ATS: id и название из src/data/ats.ts."""

    id: str
    title: str
    detail: str = ""


class RecommendationsRequest(BaseModel):
    sections: list[Section]
    problems: list[Problem]
    vacancy: str = ""


class RecommendationItem(BaseModel):
    check_id: str
    problem: str
    recommendation: str


class RecommendationsResponse(BaseModel):
    items: list[RecommendationItem] = Field(default_factory=list)


class ImproveRequest(BaseModel):
    sections: list[Section]
    problems: list[Problem]
    # навыки из отсутствующих ключевых слов вакансии, которые пользователь отметил как свои
    confirmed_skills: list[str] = Field(default_factory=list)


class Edit(BaseModel):
    section: str
    check_id: str
    original: str
    proposed: str
    reason: str


class ImproveResponse(BaseModel):
    edits: list[Edit] = Field(default_factory=list)


# ---------------------------------------------------------------------------------- промпты

RULES = """\
Ты редактор резюме. Ты правишь текст так, чтобы его прочитала система автоматического отбора
(ATS) и человек-рекрутер.

Жёсткие запреты:
- не добавляй навыки, технологии, инструменты, компании, должности, цифры и достижения,
  которых нет в резюме или в списке подтверждённых навыков;
- не меняй даты, названия компаний и должностей;
- не выдумывай метрики. Если формулировке не хватает цифры, оставь пометку
  [уточните: что именно измерить] на её месте.

Требования к формулировкам:
- пункты опыта в формате: действие + результат + технология;
- пиши на языке оригинала резюме;
- каждая правка и каждая рекомендация относится ровно к одной из переданных проблем
  и ссылается на конкретный текст этого резюме, а не на общие советы;
- отвечай только JSON, без пояснений вокруг.\
"""

RECOMMENDATIONS_PROMPT = (
    RULES
    + """

Задача: по каждой переданной проблеме объясни, что именно в этом резюме её вызывает и что
сделать. Формат ответа:
{"items": [{"check_id": "id проверки", "problem": "что не так в этом резюме",
"recommendation": "что сделать, со ссылкой на конкретный текст"}]}
"""
)

IMPROVE_PROMPT = (
    RULES
    + """

Задача: предложи конкретные замены текста. original — дословная цитата из переданного
раздела, без изменений и сокращений. proposed — переписанный вариант. Формат ответа:
{"edits": [{"section": "kind раздела", "check_id": "id проверки", "original": "дословная
цитата", "proposed": "новая формулировка", "reason": "почему так лучше"}]}

Если в разделе нечего улучшать, не придумывай правку — верни пустой список.
"""
)


def describe(sections: list[Section], problems: list[Problem], vacancy: str = "", skills: list[str] | None = None) -> str:
    """Собирает пользовательское сообщение: разделы, проблемы, вакансия и подтверждённые навыки."""

    parts = ["РЕЗЮМЕ ПО РАЗДЕЛАМ:"]
    for s in sections:
        parts.append(f"[{s.kind}] {s.label}:\n{s.text.strip() or '(пусто)'}")

    parts.append("\nНЕПРОЙДЕННЫЕ ПРОВЕРКИ:")
    for p in problems:
        parts.append(f"- {p.id}: {p.title}. Найдено: {p.detail or '—'}")

    if skills:
        parts.append("\nПОДТВЕРЖДЁННЫЕ ПОЛЬЗОВАТЕЛЕМ НАВЫКИ (их можно использовать):")
        parts.append(", ".join(skills))

    if vacancy.strip():
        parts.append("\nВАКАНСИЯ:")
        parts.append(vacancy.strip()[:4000])

    return "\n\n".join(parts)


# ------------------------------------------------------------------------------ вызов модели

def client(*, api_key: str | None = None) -> OpenAI:
    if api_key is None and (not API_KEY or not MODEL):
        raise HTTPException(
            status_code=503,
            detail="Не настроен доступ к модели: заполните LLM_API_KEY и LLM_MODEL в server/.env",
        )
    return OpenAI(base_url=BASE_URL, api_key=api_key if api_key is not None else API_KEY, timeout=TIMEOUT)


def ask(system: str, user: str, schema: type[BaseModel], label: str) -> BaseModel:
    """
    Один запрос к модели с одной повторной попыткой. Повтор нужен и на сетевой сбой,
    и на ответ, который не разобрался в нужную форму.
    """

    api = client()
    last = ""
    for attempt in (1, 2):
        try:
            response = api.chat.completions.create(
                model=MODEL,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                response_format={"type": "json_object"},
                temperature=TEMPERATURE,
                timeout=TIMEOUT,
            )
            usage = response.usage
            if usage:
                log.info(
                    "%s: токены — запрос %s, ответ %s, всего %s (попытка %s)",
                    label, usage.prompt_tokens, usage.completion_tokens, usage.total_tokens, attempt,
                )
            raw = response.choices[0].message.content or "{}"
            return schema.model_validate(json.loads(raw))
        except (json.JSONDecodeError, ValidationError) as e:
            last = f"модель вернула не тот формат: {e}"
            log.warning("%s: %s (попытка %s)", label, last, attempt)
        except Exception as e:  # сеть, таймаут, отказ провайдера
            last = str(e)
            log.warning("%s: запрос не удался — %s (попытка %s)", label, last, attempt)

    raise HTTPException(status_code=502, detail=f"Модель не ответила: {last}")


# -------------------------------------------------------------------------------- проверки

def keep_edits(edits: list[Edit], sections: list[Section], problems: list[Problem]) -> list[Edit]:
    """
    Оставляет только те правки, которым можно верить: раздел и проблема переданы в запросе,
    а original встречается в тексте раздела дословно. Остальное — выдумка модели.
    """

    by_kind = {s.kind: s.text for s in sections}
    ids = {p.id for p in problems}
    out: list[Edit] = []

    for e in edits:
        original = e.original.strip()
        proposed = e.proposed.strip()
        text = by_kind.get(e.section)

        if text is None:
            log.info("правка отброшена: нет раздела %s", e.section)
        elif e.check_id not in ids:
            log.info("правка отброшена: проверка %s не передавалась", e.check_id)
        elif not original or not proposed:
            log.info("правка отброшена: пустой original или proposed")
        elif original not in text:
            log.info("правка отброшена: original нет в разделе %s дословно", e.section)
        elif original == proposed:
            log.info("правка отброшена: текст не изменился")
        else:
            out.append(Edit(section=e.section, check_id=e.check_id, original=original,
                             proposed=proposed, reason=e.reason.strip()))

    return out


# ------------------------------------------------------------------------------ эндпоинты

from accounts import require_subscription, router as accounts_router
from materials import router as materials_router
from publications import router as publications_router
from catalog import router as catalog_router
from mock_interview import router as interview_router
from interview_voice import router as interview_voice_router
from progress import router as progress_router
from training_quiz import router as training_quiz_router
from resume_store import router as resume_router
from resume_import import hh_settings, router as resume_import_router
from vacancy_link_import import router as vacancy_link_import_router
from vacancy_preparation import router as vacancy_preparation_router
from code_review_attempts import router as code_review_attempts_router
from interview_reassessment import router as interview_reassessment_router
from skill_profiles import router as skill_profiles_router
from learner_intake import router as learner_intake_router

from github_auth import router as github_auth_router, settings as github_settings
from github_projects import router as github_projects_router
from career_sources import router as career_sources_router
from career_recordings import transcription_settings, router as career_recordings_router
from career_vacancies import router as career_vacancies_router
from career_vacancies import hh_app_token, scan_vacancies_periodically

from password_recovery import router as recovery_router

app.include_router(recovery_router)
app.include_router(accounts_router)
app.include_router(github_auth_router)
app.include_router(github_projects_router)
app.include_router(career_sources_router)
app.include_router(career_recordings_router)
app.include_router(career_vacancies_router)
app.include_router(materials_router)
app.include_router(publications_router)
app.include_router(catalog_router)
app.include_router(interview_router)
app.include_router(interview_voice_router)
app.include_router(progress_router)
app.include_router(training_quiz_router)
app.include_router(resume_router)
app.include_router(resume_import_router)
app.include_router(vacancy_link_import_router)
app.include_router(vacancy_preparation_router)
app.include_router(code_review_attempts_router)
app.include_router(interview_reassessment_router)
app.include_router(skill_profiles_router)
app.include_router(learner_intake_router)

@app.get("/api/health")
def health() -> dict[str, object]:
    return {"ok": True, "model": MODEL or None, "base_url": BASE_URL, "configured": bool(API_KEY and MODEL)}


@app.get("/api/capabilities")
def capabilities() -> dict[str, bool]:
    return {
        "hhVacancies": bool(hh_app_token()),
        "hhResumeImport": all(hh_settings()),
        "githubOAuth": github_settings() is not None,
        "recordingTranscription": bool(transcription_settings()),
    }


@app.post("/api/resume/recommendations", response_model=RecommendationsResponse, dependencies=[Depends(require_subscription)])
def recommendations(req: RecommendationsRequest) -> RecommendationsResponse:
    if not req.problems:
        return RecommendationsResponse(items=[])

    answer = ask(
        RECOMMENDATIONS_PROMPT,
        describe(req.sections, req.problems, vacancy=req.vacancy),
        RecommendationsResponse,
        "рекомендации",
    )
    assert isinstance(answer, RecommendationsResponse)

    ids = {p.id for p in req.problems}
    items = [i for i in answer.items if i.check_id in ids and i.recommendation.strip()]
    log.info("рекомендации: получено %s, оставлено %s", len(answer.items), len(items))
    return RecommendationsResponse(items=items)


@app.post("/api/resume/improve", response_model=ImproveResponse, dependencies=[Depends(require_subscription)])
def improve(req: ImproveRequest) -> ImproveResponse:
    if not req.problems:
        return ImproveResponse(edits=[])

    answer = ask(
        IMPROVE_PROMPT,
        describe(req.sections, req.problems, skills=req.confirmed_skills),
        ImproveResponse,
        "доработка",
    )
    assert isinstance(answer, ImproveResponse)

    edits = keep_edits(answer.edits, req.sections, req.problems)
    log.info("доработка: предложено %s, прошло проверку %s", len(answer.edits), len(edits))
    return ImproveResponse(edits=edits)
