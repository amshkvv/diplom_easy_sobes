"""Локальный поиск образцов тона интервьюера. Индекс собирает interview_examples_cli."""

import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import unicodedata
from collections import Counter
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Literal, TypeVar

from pydantic import (
    BaseModel, ConfigDict, Field, StringConstraints, ValidationError, ValidationInfo, field_validator, model_validator,
)


CURATED_PATH = Path(__file__).resolve().parent / 'interview_data' / 'transcript_examples.jsonl'
BANK_DIRECTORY = CURATED_PATH.parent.parent / 'materials' / 'bank'
_TONES_BY_LEVEL = {'easy': ('soft',), 'standard': ('soft', 'firm'), 'strict': ('firm',)}
_INDEX_VERSION = 1  # При изменении схемы или векторизации индекс нужно пересобрать.
_VECTOR_DIMENSIONS = 4096
_REPLIES = ('question', 'answer', 'followup')
_TOKEN = re.compile(r'[^\W_]+', re.UNICODE)
_PRIVATE_TEXT = re.compile(
    r'https?://|www\.|[\w.+-]+@[\w.-]+\.[a-zа-я]{2,}|(?<!\w)@[\w.-]{2,}'
    r'|(?<!\w)\+?\d(?:[ ().-]*\d){8,}(?!\w)'
    r'|(?:/(?:Users|home)/|[a-z]:\\(?:Users|Documents)\\)',
    re.IGNORECASE,
)
_SWIFT_ATTRIBUTES = re.compile(r'(?<!\w)@(?:escaping|Published)(?![\w-]|\.\w)')

Move = Literal['mechanism', 'change_condition', 'edge_case', 'counterexample', 'tradeoff', 'hint']
MOVE_LABELS: dict[Move, str] = {
    'mechanism': 'Механизм',
    'change_condition': 'Смена условия',
    'edge_case': 'Крайний случай',
    'counterexample': 'Контрпример',
    'tradeoff': 'Компромисс',
    'hint': 'Подсказка',
}
Tone = Literal['soft', 'firm']
Slug = Annotated[str, StringConstraints(pattern=r'^[a-z0-9][a-z0-9-]{0,49}$')]
SourceId = Annotated[str, StringConstraints(pattern=r'^t[0-9]{2,6}$')]
LineNumber = Annotated[int, Field(ge=1)]
Topic = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Reply = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, hide_input_in_errors=True)


class LineSpan(StrictModel):
    start_line: LineNumber
    end_line: LineNumber

    @model_validator(mode='after')
    def check_order(self):
        if self.end_line < self.start_line:
            raise ValueError('Конец диапазона предшествует началу.')
        return self


class Provenance(LineSpan):
    source: SourceId


class Example(StrictModel):
    id: Slug
    stack: Slug
    topic: Topic
    focus: Topic
    move: Move
    tone: Tone
    question: Reply
    answer: Reply
    followup: Reply
    provenance: Provenance

    @field_validator('topic', 'focus', *_REPLIES)
    @classmethod
    def check_text(cls, value: str, info: ValidationInfo) -> str:
        text_for_privacy_check = _SWIFT_ATTRIBUTES.sub('', value)
        if _PRIVATE_TEXT.search(text_for_privacy_check) or any(
            unicodedata.category(char).startswith('C') for char in value
        ):
            raise ValueError('Удали контакты, ссылки, пути и управляющие символы.')
        if info.field_name in _REPLIES and not re.search('[а-яё]', value, re.IGNORECASE):
            raise ValueError('Напиши по-русски.')
        return value


def index_path() -> Path:
    override = os.environ.get('INTERVIEW_EXAMPLES_DB')
    if override:
        return Path(override).expanduser()
    cache_home = Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache').expanduser()
    return cache_home / 'prep-frontend' / 'interview_examples.sqlite3'


Row = TypeVar('Row', bound=StrictModel)


def read_jsonl(path: Path, schema: type[Row]) -> Iterator[Row]:
    with path.open(encoding='utf-8-sig') as file:
        for line_num, line in enumerate(file, 1):
            if line.strip():
                try:
                    yield schema.model_validate_json(line)
                except ValidationError as error:
                    fields = ', '.join('.'.join(map(str, item['loc'])) or 'запись'
                                       for item in error.errors(include_input=False))
                    raise ValueError(f'Некорректный JSONL, строка {line_num}, поля {fields}.') from None


def _tokens(text: str) -> list[str]:
    return _TOKEN.findall(unicodedata.normalize('NFKC', text).casefold().replace('ё', 'е'))


def _comparison(text: str) -> str:
    return ' '.join(_tokens(text))


def validate_examples(rows: list[Example]) -> None:
    seen_ids = set()
    seen_pairs = set()
    bank = {}
    for row in rows:
        key = (row.stack, _comparison(row.question), _comparison(row.followup))
        if row.id in seen_ids or key in seen_pairs:
            raise ValueError(f'Дублирующийся пример {row.id}.')
        if row.stack not in bank:
            bank[row.stack] = _bank_questions(row.stack)
        if any(text in bank[row.stack] for text in key[1:]):
            raise ValueError(f'Пример {row.id} повторяет вопрос из банка.')
        seen_ids.add(row.id)
        seen_pairs.add(key)


def _bank_questions(stack: str) -> set[str]:
    try:
        rows = json.loads((BANK_DIRECTORY / f'{stack}.json').read_bytes())
    except FileNotFoundError:
        return set()
    return {_comparison(row[field]) for row in rows if row.get('kind') == 'question'
            for field in ('title', 'body') if isinstance(row.get(field), str) and row[field].strip()}


def _embedding(text: str) -> dict[int, float]:
    features = Counter()
    for token in set(_tokens(text)):
        features[f'w:{token}'] += 3
        padded = f'^{token}$'
        for i in range(len(padded) - 2):
            features[f'g:{padded[i:i + 3]}'] += 1

    bins = Counter()
    for feature, weight in features.items():
        digest = hashlib.blake2s(feature.encode(), digest_size=4).digest()
        bins[int.from_bytes(digest, 'big') % _VECTOR_DIMENSIONS] += weight
    norm = math.sqrt(sum(weight ** 2 for weight in bins.values()))
    return {bucket: weight / norm for bucket, weight in sorted(bins.items())}


@contextmanager
def atomic_destination(path: Path) -> Iterator[Path]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as directory:
        staged = Path(directory) / path.name
        yield staged
        os.replace(staged, path)


def build_index(source: Path, destination: Path) -> int:
    if source.resolve() == destination.resolve():
        raise ValueError('Для JSONL и SQLite укажи разные файлы.')
    rows = list(read_jsonl(source, Example))
    validate_examples(rows)

    with atomic_destination(destination) as staged:
        with closing(sqlite3.connect(staged)) as db, db:
            staged.chmod(0o600)
            db.execute(f'PRAGMA user_version = {_INDEX_VERSION}')
            db.execute('''
                CREATE TABLE examples (
                    id TEXT PRIMARY KEY, stack TEXT NOT NULL, move TEXT NOT NULL, tone TEXT NOT NULL,
                    topic TEXT NOT NULL, focus TEXT NOT NULL, question TEXT NOT NULL, answer TEXT NOT NULL,
                    followup TEXT NOT NULL, vector TEXT NOT NULL
                )
            ''')
            db.execute('CREATE INDEX examples_filter ON examples (stack, move, tone)')
            db.executemany('INSERT INTO examples VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)', (
                (row.id, row.stack, row.move, row.tone, row.topic, row.focus, row.question, row.answer,
                 row.followup, json.dumps(_embedding(f'{row.topic} {row.focus}')))
                for row in rows
            ))
    return len(rows)


def retrieve_examples(*, stack: str, topic: str, move: str, level: str, limit: int = 3) -> list[dict]:
    """Вернуть образцы разговорного тона для указанного стека и типа уточнения."""
    stack, move, level = (value.strip().lower() for value in (stack, move, level))
    tones = _TONES_BY_LEVEL.get(level)
    if not tones or move not in MOVE_LABELS or not stack or limit <= 0:
        return []
    path = index_path()
    if not path.is_file():
        return []

    query = _embedding(topic)
    prompt_key = _comparison(topic)
    try:
        with closing(sqlite3.connect(f'{path.resolve().as_uri()}?mode=ro', uri=True)) as db:
            if db.execute('PRAGMA user_version').fetchone()[0] != _INDEX_VERSION:
                return []
            db.row_factory = sqlite3.Row
            placeholders = ', '.join('?' for _ in tones)
            candidates = db.execute(
                f'SELECT * FROM examples WHERE stack = ? AND move = ? AND tone IN ({placeholders})',
                (stack, move, *tones),
            )
            ranked = []
            for candidate in candidates:
                if any(prompt_key == _comparison(candidate[field]) for field in ('question', 'followup')):
                    continue
                row = dict(candidate)
                vector = json.loads(row.pop('vector'))
                score = sum(query.get(int(bucket), 0.0) * weight for bucket, weight in vector.items())
                row.update(usage='tone_only', move_label=MOVE_LABELS[move])
                ranked.append((score, row))
    except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError):
        logging.getLogger(__name__).warning('Индекс примеров интервью недоступен.')
        return []

    ranked.sort(key=lambda result: (-result[0], result[1]['id']))
    return [row for _, row in ranked[:limit]]
