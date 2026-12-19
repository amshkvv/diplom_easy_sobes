import hmac
import os
import re
from contextlib import ExitStack
from typing import Literal
from uuid import UUID

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from openai import OpenAIError
from python_multipart.exceptions import MultipartParseError
from starlette.concurrency import run_in_threadpool
from starlette.background import BackgroundTask
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect

from accounts import CurrentUser, Db
from models import now_ms


router = APIRouter(prefix='/api/mock-interviews')
MAX_AUDIO_BYTES = 8 * 1024 * 1024
MAX_MULTIPART_BYTES = MAX_AUDIO_BYTES + 16 * 1024
MAX_TTS_CHARS = 4096
DEFAULT_STT_MODEL = 'openai/gpt-4o-mini-transcribe'
DEFAULT_TTS_MODEL = 'openai/gpt-4o-mini-tts'
INTERVIEW_VOICE = 'onyx'
SPEECH_ERROR = 'Не удалось озвучить сообщение. Попробуй ещё раз.'
_SENTENCE_END = re.compile(r'[.!?](?:[»”"])?(?=\s+\S)')
_ABBREVIATION = re.compile(r'(?:\b[а-яa-z]|\b(?:напр|рис|см|гл|им|стр|etc|vs))\.$', re.I)
INTERVIEW_DELIVERY = (
    'Говори по-русски как на обычном техническом созвоне. Держи ровный разговорный темп и громкость. '
    'Интонация мягкая. Вопрос звучит как вопрос, с небольшим естественным изменением тона. '
    'Между реакцией и вопросом уместна короткая пауза. Условие и сам вопрос произноси одной фразой. '
    'Произноси названия API, технологии и сокращения разборчиво. '
    'Озвучивай только переданные слова в исходном порядке. '
    'Пропускай символы разметки и произноси слова обычным тоном.'
)
PROFILE_DELIVERY = {
    'easy': 'Говори доброжелательно, как с коллегой, которому задаёшь вопрос.',
    'standard': 'Говори спокойным разговорным тоном.',
    'strict': 'Говори чётко и сдержанно, сохраняя обычную разговорную громкость.',
}
VOICE_RECEIPT_TTL_MS = 5 * 60_000
PRIVATE_HEADERS = {'Cache-Control': 'private, no-store'}
TOO_LARGE = 'Размер записи должен быть не больше 8 МиБ.'
INVALID_UPLOAD = 'Не удалось прочитать загруженную запись.'
UNSUPPORTED_AUDIO = 'Загрузи запись в формате WebM, MP4, M4A или WAV.'


def split_speech(text: str) -> tuple[str, str]:
    stripped = text.strip()
    if not stripped:
        return '', ''
    for stop in _SENTENCE_END.finditer(stripped):
        prefix = stripped[:stop.end()]
        if (len(prefix) < 8 or prefix.count('`') % 2 or prefix.count('"') % 2
                or prefix.count('«') != prefix.count('»') or _ABBREVIATION.search(prefix)):
            continue
        tail = stripped[stop.end():].lstrip()
        if tail[0] in ('-', '—', ',', ';'):
            continue
        return prefix, tail
    return text, ''


def _speech_stream(gateway, options: dict) -> StreamingResponse:
    resources = ExitStack()
    try:
        response = resources.enter_context(gateway.audio.speech.with_streaming_response.create(**options))
        chunks = iter(response.iter_bytes())
        first = next(chunks)
        while len(first) < 3:
            first += next(chunks)
        if (not (first.startswith(b'ID3') or (first[0] == 255 and first[1] & 224 == 224))
                or len(first) > MAX_AUDIO_BYTES):
            raise HTTPException(502, SPEECH_ERROR)
    except (OpenAIError, httpx.HTTPError, StopIteration):
        resources.close()
        raise HTTPException(502, SPEECH_ERROR) from None
    except BaseException:
        resources.close()
        raise

    def body():
        try:
            yield first
            total = len(first)
            for chunk in chunks:
                total += len(chunk)
                if total > MAX_AUDIO_BYTES:
                    raise RuntimeError(SPEECH_ERROR)
                yield chunk
        except (OpenAIError, httpx.HTTPError):
            raise RuntimeError(SPEECH_ERROR) from None
        finally:
            resources.close()

    return StreamingResponse(body(), media_type='audio/mpeg', headers=PRIVATE_HEADERS,
                             background=BackgroundTask(resources.close))

# Каноническое имя и MIME для шлюза, независимо от имени файла в запросе.
AUDIO_FORMATS = {
    'audio/webm': ('webm', 'audio/webm'),
    'video/webm': ('webm', 'video/webm'),
    'audio/mp4': ('mp4', 'audio/mp4'),
    'video/mp4': ('mp4', 'video/mp4'),
    'audio/m4a': ('m4a', 'audio/mp4'),
    'audio/x-m4a': ('m4a', 'audio/mp4'),
    'audio/wav': ('wav', 'audio/wav'),
    'audio/wave': ('wav', 'audio/wav'),
    'audio/x-wav': ('wav', 'audio/wav'),
    'audio/vnd.wave': ('wav', 'audio/wav'),
}


class AudioMultipartParser(MultiPartParser):
    spool_max_size = MAX_MULTIPART_BYTES


def _matches_format(data: bytes, extension: str) -> bool:
    if extension == 'webm':
        return data.startswith(b'\x1a\x45\xdf\xa3')
    if extension == 'wav':
        return data.startswith(b'RIFF') and data[8:12] == b'WAVE'
    return data[4:8] == b'ftyp'  # MP4 и M4A


async def _read_audio(request: Request) -> tuple[str, bytes, str]:
    if request.headers.get('content-type', '').partition(';')[0].strip().lower() != 'multipart/form-data':
        raise HTTPException(422, 'Прикрепи запись в поле audio.')

    content_length = request.headers.get('content-length')
    if content_length is not None:
        try:
            length = int(content_length)
        except ValueError:
            raise HTTPException(400, INVALID_UPLOAD) from None
        if length > MAX_MULTIPART_BYTES:
            raise HTTPException(413, TOO_LARGE)

    async def bounded_stream():
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_MULTIPART_BYTES:
                raise HTTPException(413, TOO_LARGE)
            yield chunk

    parser = AudioMultipartParser(request.headers, bounded_stream(), max_files=1, max_fields=0)
    try:
        form = await parser.parse()
    except (MultiPartException, MultipartParseError, ClientDisconnect):
        raise HTTPException(400, INVALID_UPLOAD) from None

    try:
        upload = form.get('audio')
        if not isinstance(upload, UploadFile):
            raise HTTPException(422, 'Прикрепи запись в поле audio.')
        if upload.size is not None and upload.size > MAX_AUDIO_BYTES:
            raise HTTPException(413, TOO_LARGE)
        content_type = (upload.content_type or '').partition(';')[0].strip().lower()
        if content_type not in AUDIO_FORMATS:
            raise HTTPException(415, UNSUPPORTED_AUDIO)
        data = await upload.read(MAX_AUDIO_BYTES + 1)
    finally:
        await form.close()

    if len(data) > MAX_AUDIO_BYTES:
        raise HTTPException(413, TOO_LARGE)
    if not data:
        raise HTTPException(422, 'Запись пустая. Запиши ответ ещё раз.')
    extension, media_type = AUDIO_FORMATS[content_type]
    if not _matches_format(data, extension):
        raise HTTPException(415, UNSUPPORTED_AUDIO)
    return f'audio.{extension}', data, media_type


def _recognize(audio: tuple[str, bytes, str]) -> str:
    from main import client

    error_detail = 'Не удалось распознать речь. Попробуй ещё раз.'
    try:
        result = client(api_key=os.getenv('INTERVIEW_STT_API_KEY') or None).audio.transcriptions.create(
            model=os.getenv('INTERVIEW_STT_MODEL') or DEFAULT_STT_MODEL,
            file=audio, language='ru', response_format='json',
        )
    except OpenAIError:
        raise HTTPException(502, error_detail) from None

    text = getattr(result, 'text', None)
    if not isinstance(text, str):
        raise HTTPException(502, error_detail)
    return text.strip()


def _voice_receipt(session_id: str, revision: int, received_at: int, text: str) -> str:
    key = os.getenv('INTERVIEW_STT_API_KEY') or os.getenv('LLM_API_KEY')
    if not key:
        raise HTTPException(503, 'Сервис распознавания речи не настроен.')
    message = f'mock-interview/voice/{session_id}/{revision}/{received_at}/{text}'
    signature = hmac.digest(key.encode(), message.encode(), 'sha256').hex()
    return f'{received_at}.{signature}'


def voice_received_at(receipt: str, session_id: str, revision: int, text: str, now: int) -> int:
    timestamp = int(receipt.partition('.')[0])
    if not 0 <= now - timestamp <= VOICE_RECEIPT_TTL_MS or not hmac.compare_digest(
        receipt, _voice_receipt(session_id, revision, timestamp, text),
    ):
        raise HTTPException(422, 'Расшифровка изменилась или устарела. Запиши ответ ещё раз.')
    return timestamp


@router.get(
    '/{session_id}/messages/{message_id}/audio',
    response_class=Response,
    responses={200: {'content': {'audio/mpeg': {'schema': {'type': 'string', 'format': 'binary'}}}}},
)
def message_audio(session_id: UUID, message_id: str, db: Db, user: CurrentUser,
                  part: Literal['head', 'tail'] | None = None) -> Response:
    from main import client
    from mock_interview import authorized_session

    interview = authorized_session(db, user, session_id)
    message = next((entry for entry in interview.messages if entry.get('id') == message_id), None)
    if message is None or message.get('role') != 'interviewer':
        raise HTTPException(404, 'Сообщение интервьюера не найдено.')
    text = message.get('text')
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_TTS_CHARS:
        raise HTTPException(422, 'Это сообщение нельзя озвучить.')
    model = os.getenv('INTERVIEW_TTS_MODEL') or DEFAULT_TTS_MODEL
    model_name = model.removeprefix('openai/')
    options: dict[str, str] = {}
    if model_name == 'gpt-4o-mini-tts' or model_name.startswith('gpt-4o-mini-tts-'):
        delivery = PROFILE_DELIVERY.get(interview.settings.get('level'), PROFILE_DELIVERY['standard'])
        options['instructions'] = f'{INTERVIEW_DELIVERY} {delivery}'
    db.rollback()

    if part is not None:
        head, tail = split_speech(text)
        text = head if part == 'head' else tail
        if not text:
            raise HTTPException(404, 'Этой части реплики нет.')
    speech_options = {'model': model, 'voice': INTERVIEW_VOICE, 'input': text, 'response_format': 'mp3', **options}
    gateway = client(api_key=os.getenv('INTERVIEW_TTS_API_KEY') or None)
    if part is not None:
        return _speech_stream(gateway, speech_options)
    try:
        result = gateway.audio.speech.create(**speech_options)
        audio = getattr(result, 'content', None)
    except OpenAIError:
        raise HTTPException(502, SPEECH_ERROR) from None
    if not isinstance(audio, bytes) or not 0 < len(audio) <= MAX_AUDIO_BYTES:
        raise HTTPException(502, SPEECH_ERROR)
    return Response(audio, media_type='audio/mpeg', headers=PRIVATE_HEADERS)


@router.post(
    '/{session_id}/transcription',
    openapi_extra={'requestBody': {'required': True, 'content': {'multipart/form-data': {'schema': {
        'type': 'object', 'required': ['audio'], 'additionalProperties': False,
        'properties': {'audio': {'type': 'string', 'format': 'binary'}},
    }}}}},
)
async def transcribe_audio(session_id: UUID, request: Request, response: Response, db: Db, user: CurrentUser) -> dict[str, str]:
    from mock_interview import answer_budget, authorized_session

    interview = await run_in_threadpool(authorized_session, db, user, session_id)
    if interview.status != 'active':
        raise HTTPException(409, 'Расшифровка доступна во время собеседования.')
    deadline_at = interview.deadline_at
    if deadline_at is None and answer_budget(interview) is not None:
        raise HTTPException(409, 'Интервьюер ещё не ждёт ответа')
    revision = interview.revision
    await run_in_threadpool(db.rollback)

    audio = await _read_audio(request)
    received_at = now_ms()
    if deadline_at is not None and received_at >= deadline_at:
        raise HTTPException(409, 'Время на запись ответа вышло.')
    text = await run_in_threadpool(_recognize, audio)
    response.headers.update(PRIVATE_HEADERS)
    result = {'text': text}
    if text and deadline_at is not None:
        result['receipt'] = _voice_receipt(str(session_id), revision, received_at, text)
    return result
