import json
import logging
import time
from threading import Lock
from typing import TypeVar

from fastapi import HTTPException
from openai import BadRequestError, OpenAIError
from pydantic import BaseModel, ValidationError

Result = TypeVar('Result', bound=BaseModel)
log = logging.getLogger(__name__)
_json_only_models: set[str] = set()
_format_lock = Lock()


def _rejects_schema(error: BadRequestError) -> bool:
    message = str(error).casefold()
    return ('json_schema' in message or 'response_format' in message) and any(
        word in message for word in ('unsupported', 'not support', 'invalid', 'only', 'allowed')
    )


def ask_json(system: str, payload: dict, schema: type[Result], label: str, *,
             temperature: float, model: str | None = None) -> Result:
    from main import MODEL, client

    active_model = model or MODEL
    gateway = client().with_options(max_retries=0)
    shape = schema.model_json_schema()
    schema_instruction = '\n\nВерни один JSON-объект по схеме: ' + json.dumps(shape, ensure_ascii=False)
    messages = [
        {'role': 'system', 'content': system + schema_instruction},
        {'role': 'user', 'content': json.dumps(payload, ensure_ascii=False)},
    ]
    with _format_lock:
        native_schema = active_model not in _json_only_models
    for attempt in (1, 2):
        response_format = (
            {'type': 'json_schema', 'json_schema': {'name': schema.__name__, 'strict': True, 'schema': shape}}
            if native_schema else {'type': 'json_object'}
        )
        started = time.monotonic()
        try:
            response = gateway.chat.completions.create(
                model=active_model, messages=messages, temperature=temperature, response_format=response_format,
            )
            usage = response.usage
            if usage:
                log.info('%s %s: %s входных, %s выходных токенов, %.2f с',
                         label, active_model, usage.prompt_tokens, usage.completion_tokens, time.monotonic() - started)
            content = response.choices[0].message.content if response.choices else None
            return schema.model_validate_json(content or '{}')
        except BadRequestError as error:
            if native_schema and _rejects_schema(error):
                native_schema = False
                with _format_lock:
                    _json_only_models.add(active_model)
                log.info('%s %s: шлюз поддерживает JSON без серверной схемы', label, active_model)
                continue
            log.warning('%s %s: шлюз отклонил запрос (%s)', label, active_model, error.status_code)
            break
        except (OpenAIError, ValidationError) as error:
            log.warning('%s %s: %s, попытка %s', label, active_model, type(error).__name__, attempt)
    raise HTTPException(502, 'Не удалось получить ответ от ИИ-интервьюера. Попробуй ещё раз.')
