import json
import re
from dataclasses import dataclass
from pathlib import Path
from random import shuffle
from typing import Callable, get_args
from urllib.parse import quote

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from catalog import PUBLICATION_TYPES, CatalogItem, Grade
from interview_rubrics import GroundingError
from materials import BANK_MANIFEST, REVIEW_MANIFEST, STACK_SLUGS
from models import Publication
from publications import visible_publications


_BLOCKS = {'theory': 'question', 'live': 'livecoding', 'review': 'review'}
_LABELS = {'theory': 'Теория', 'live': 'Лайвкодинг', 'review': 'Код-ревью'}
_DEFAULT_COUNTS = {'theory': 6, 'live': 2, 'review': 2}
_DIAGNOSTIC_QUESTIONS = 6
_GRADES = get_args(Grade)
_DIFFICULTIES = ('Легко', 'Средне', 'Сложно')
_DIFFICULTY_BY_GRADE = (0, 0, 1, 2, 2)

# Бюджет на один вопрос с условием, диффом и эталоном.
_MATERIAL_LIMIT = 16_000
_REFERENCE_LIMIT = 8_000
_RUBRIC_ATTEMPTS_PER_QUESTION = 3


@dataclass(frozen=True)
class _Candidate:
    data: dict
    from_bank: bool = False


def _read_json(path: Path):
    return json.loads(path.read_bytes())


def _listed(manifest: Path, stack: str) -> bool:
    return any(entry['stack'] == stack for entry in _read_json(manifest))


def _stack_rows(manifest: Path, stack: str) -> list[dict]:
    try:
        return _read_json(manifest.with_name(f'{stack}.json'))
    except FileNotFoundError:
        return []


def _candidates(db: Session, stack: str, kinds: set[str]) -> dict[str, dict[str, _Candidate]]:
    bank_allowed = _listed(BANK_MANIFEST, stack)
    review_allowed = _listed(REVIEW_MANIFEST, stack)
    if stack not in STACK_SLUGS and not (bank_allowed or review_allowed):
        raise HTTPException(422, f'Стек «{stack}» недоступен для собеседования. Выбери другой стек.')

    pools: dict[str, dict[str, _Candidate]] = {kind: {} for kind in kinds}
    publication_kinds = {type_: kind for kind, type_ in PUBLICATION_TYPES.items() if kind in kinds}
    if publication_kinds:
        company_slugs = {}
        if bank_allowed:
            for data in _stack_rows(BANK_MANIFEST, stack):
                for company in data['companies']:
                    company_slugs[company['name'].lower()] = company['slug']
                    company_slugs[company['slug'].lower()] = company['slug']
                if data['kind'] in kinds:
                    pools[data['kind']][data['id']] = _Candidate(data, from_bank=True)

        query = visible_publications(stack).where(Publication.type.in_(publication_kinds))
        for row in db.scalars(query):
            name = row.company.lower()
            companies = []
            if name:
                # Тот же слаг для публикации, что используется при выборе компании на клиенте.
                slug = company_slugs.get(name) or 'user-' + quote(name, safe="!~*'()")
                companies.append({'slug': slug, 'name': row.company})
            data = {
                'title': row.title, 'body': row.body, 'answer': row.answer, 'topic': row.topic,
                'grades': [row.grade], 'companies': companies,
            }
            pools[publication_kinds[row.type]].setdefault(row.id, _Candidate(data))

    if review_allowed and 'review' in kinds:
        pools['review'].update(
            (data['slug'], _Candidate(data)) for data in _stack_rows(REVIEW_MANIFEST, stack)
        )

    query = select(CatalogItem).where(CatalogItem.stack == stack, CatalogItem.kind.in_(kinds))
    for row in db.scalars(query):
        pool = pools[row.kind]
        if row.archived:
            pool.pop(row.id, None)
        elif row.data is not None and (not row.id.startswith('pub-') or row.id in pool):
            pool[row.id] = _Candidate(row.data)
    return pools


def _normalized(text: str) -> str:
    return ' '.join(text.casefold().split())


def _focus_hits(data: dict, focus: set[str]) -> int:
    if not focus:
        return 0
    fields = (data.get(key, '') for key in ('title', 'name', 'topic', 'categoryLabel', 'body', 'markdownBody'))
    terms = [*fields, *data.get('tags', []), *data.get('statement', [])]
    searchable = _normalized(' '.join(text[:_MATERIAL_LIMIT] for text in terms))
    return sum(word in searchable for word in focus)


def _positions(block: str, data: dict) -> tuple[int, ...]:
    if block == 'review':
        difficulty = data.get('difficulty')
        return (_DIFFICULTIES.index(difficulty),) if difficulty in _DIFFICULTIES else ()
    return tuple(_GRADES.index(grade) for grade in data.get('grades', []) if grade in _GRADES)


def _code_block(code: str, lang: str = '') -> str:
    closing_lines = re.findall(r'^[ \t]*(`{3,})[ \t]*\r?$', code, re.MULTILINE)
    longest = max(map(len, closing_lines), default=0)
    fence = '`' * max(3, longest + 1)
    lang = lang if re.fullmatch(r'[a-zA-Z0-9+#-]*', lang) else ''
    if not code.endswith('\n'):
        code += '\n'
    return f'{fence}{lang}\n{code}{fence}'


def _is_fenced(code: str) -> bool:
    lines = code.strip('\r\n').splitlines()
    if len(lines) < 2:
        return False
    opening = re.match(r'^ {0,3}(`{3,}|~{3,})', lines[0])
    if opening is None:
        return False
    fence = opening[1]
    closing = rf' {{0,3}}{fence[0]}{{{len(fence)},}}[ \t]*'
    return re.fullmatch(closing, lines[-1]) is not None


def _markdown_list(items: list[str], ordered: bool = False) -> str:
    return '\n'.join(f'{index}. {item}' if ordered else f'- {item}' for index, item in enumerate(items, 1))


def _review_body(data: dict) -> str:
    sections = list(data.get('statement', []))
    for block in data.get('blocks', []):
        if block['heading']:
            sections.append(f'### {block["heading"]}')
        sections.extend(block['paragraphs'])
        if block['items']:
            sections.append(_markdown_list(block['items']))
    return '\n\n'.join(sections)


def _snapshot(block: str, item_id: str, candidate: _Candidate) -> dict | None:
    data = candidate.data
    source_title = data['title']
    title = (data.get('name') or source_title).strip()
    body = data.get('body', '')
    if not body.strip() and block == 'review':
        body = data.get('markdownBody') or _review_body(data)
    if not body.strip():
        body = source_title if source_title.strip() else title
        if block == 'live' and candidate.from_bank and body and not _is_fenced(body):
            body = _code_block(body)
    if not body.strip():
        return None
    return {
        'id': item_id, 'kind': block, 'title': (title or body.strip())[:600], 'body': body,
        'topic': data.get('topic') or data.get('categoryLabel', ''),
        'files': data.get('files', []), 'environment': data.get('environment', []),
        'reference': '',
    }


def _markdown_table(head: list[str], rows: list[list[str]]) -> str:
    def row(cells):
        return '| ' + ' | '.join(cell.replace('|', r'\|').replace('\n', ' ') for cell in cells) + ' |'

    return '\n'.join(row(cells) for cells in [head, ['---'] * len(head), *rows])


def _answer_text(blocks: list[dict]) -> str:
    parts = []
    for block in blocks:
        kind = block['type']
        if kind in ('paragraph', 'markdown'):
            parts.append(block['text'])
        elif kind == 'heading':
            parts.append(f'### {block["text"]}')
        elif kind == 'list':
            parts.append(_markdown_list(block['items'], block['ordered']))
        elif kind == 'code':
            parts.append(_code_block(block['code'], block['lang']))
        elif kind == 'table' and block['head']:
            parts.append(_markdown_table(block['head'], block['rows']))
    return '\n\n'.join(part for part in parts if part.strip())


def _reference(stack: str, item_id: str, candidate: _Candidate, shards: dict) -> str:
    if not candidate.from_bank:
        answer = candidate.data.get('answer', '')
        return answer if answer.strip() else ''

    # FNV-1a, как в scripts/scrape_common.py и src/data/bank.ts.
    hash_value = 2166136261
    for byte in item_id.encode('utf-8'):
        hash_value = ((hash_value ^ byte) * 16777619) & 0xFFFFFFFF
    shard = f'{hash_value % 256:02x}'
    if shard not in shards:
        path = BANK_MANIFEST.parent / 'answers' / stack / f'{shard}.json'
        try:
            shards[shard] = _read_json(path)
        except FileNotFoundError:
            shards[shard] = {}
    return _answer_text(shards[shard].get(item_id, []))


def _json_text(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def select_materials(
    db: Session, *, stack: str, grade: str, company: str, counts: dict[str, int] | None,
    focus: list[str], level: str, topic: str | None = None, vacancy_topics: tuple[str, ...] = (),
    prepare_rubric: Callable[[dict], list[dict]] | None = None,
    cached_rubric: Callable[[dict], list[dict] | None] | None = None,
    diagnostic: bool = False,
    diagnostic_count: int = _DIAGNOSTIC_QUESTIONS, exact_grade: bool = False,
    allowed_ids: tuple[str, ...] | None = None, excluded_ids: set[str] | None = None,
) -> list[dict]:
    """Собирает снимок вопросов для интервью. Эталон предназначен для проверки ответа на сервере."""
    if grade not in _GRADES:
        raise HTTPException(422, 'Выбери грейд для собеседования.')
    focused_topics = set(vacancy_topics)
    if topic is not None:
        focused_topics.add(topic)
    focused = bool(focused_topics)
    automatic = diagnostic or focused or counts is None
    if diagnostic:
        requested = {'theory': diagnostic_count}
    elif vacancy_topics:
        requested = {'theory': len(focused_topics)}
    elif focused:
        requested = {'theory': 3}
    else:
        requested = _DEFAULT_COUNTS if counts is None else counts
    kinds = {kind for block, kind in _BLOCKS.items() if requested.get(block, 0) > 0}
    if not kinds:
        return []
    pools = _candidates(db, stack, kinds)
    grade_index = _GRADES.index(grade)
    company = company.strip().lower()
    focus_terms = {_normalized(term) for term in focus} - {''}
    result: list[dict] = []
    seen_ids = set(excluded_ids or ())
    seen_topics: set[str] = set()
    shards: dict = {}
    shortages = []
    rubric_attempted: set[str] = set()
    rubric_rejected: set[str] = set()
    rubric_attempts: dict[str, int] = {}
    advanced_picked = False

    for block, kind in _BLOCKS.items():
        if kind not in kinds:
            continue
        count = requested[block]
        rubric_limit = (1 if vacancy_topics or diagnostic else count) * _RUBRIC_ATTEMPTS_PER_QUESTION
        company_filter = company if block != 'review' else ''
        target = _DIFFICULTY_BY_GRADE[grade_index] if block == 'review' else grade_index
        ranked = []
        for item_id, candidate in pools[kind].items():
            if allowed_ids is not None and item_id not in allowed_ids:
                continue
            data = candidate.data
            if focused and data.get('topic') not in focused_topics:
                continue
            if company_filter and not any(c['slug'].lower() == company_filter for c in data.get('companies', [])):
                continue
            positions = (target,) if allowed_ids is not None else _positions(block, data)
            if exact_grade and target not in positions:
                continue
            distance = min((abs(pos - target) for pos in positions), default=len(_GRADES))
            rank = (distance, -_focus_hits(data, focus_terms), allowed_ids.index(item_id) if allowed_ids else 0)
            next_grade = target + 1 in positions and target not in positions
            ranked.append((rank, item_id, candidate, next_grade))
        shuffle(ranked)
        ranked.sort(key=lambda entry: entry[0])
        picked: list[dict] = []
        seen_prompts = set()
        for cached_only in ((True, False) if cached_rubric is not None else (False,)):
            if len(picked) >= count or (not cached_only and topic is not None and not vacancy_topics and picked):
                break
            advanced = [entry for entry in ranked if entry[-1]] if level == 'strict' and not advanced_picked else []
            for group, limit in ((advanced, 1), (ranked, count)):
                for _, item_id, candidate, next_grade in group:
                    if len(picked) >= limit:
                        break
                    if item_id in seen_ids or item_id in rubric_rejected:
                        continue
                    if vacancy_topics and candidate.data.get('topic') in seen_topics:
                        continue
                    item = _snapshot(block, item_id, candidate)
                    if item is None:
                        continue
                    topic_key = _normalized(item['topic']) if diagnostic else item['topic']
                    if diagnostic and (not topic_key or topic_key in seen_topics):
                        continue
                    size = len(_json_text(item))
                    if size > _MATERIAL_LIMIT:
                        continue
                    prompt = (
                        _normalized(item['title']),
                        _normalized(item['body']) if block == 'theory' else item['body'].strip(),
                        _json_text(item['files']),
                    )
                    if prompt in seen_prompts:
                        continue
                    answer = _reference(stack, item_id, candidate, shards)
                    if len(answer) <= _REFERENCE_LIMIT and size + len(_json_text(answer)) - 2 <= _MATERIAL_LIMIT:
                        item['reference'] = answer
                    if (focused or diagnostic) and not item['reference']:
                        continue
                    if cached_only:
                        try:
                            rubric = cached_rubric(item)
                        except GroundingError:
                            rubric_rejected.add(item_id)
                            continue
                        if rubric is None:
                            continue
                        item['rubric'] = rubric
                    elif prepare_rubric is not None:
                        attempts = rubric_attempts.get(topic_key, 0)
                        if item_id in rubric_attempted or attempts >= rubric_limit:
                            continue
                        if diagnostic and len(rubric_attempted) >= count * _RUBRIC_ATTEMPTS_PER_QUESTION:
                            break
                        rubric_attempted.add(item_id)
                        rubric_attempts[topic_key] = attempts + 1
                        try:
                            item['rubric'] = prepare_rubric(item)
                        except GroundingError:
                            continue
                    if level == 'strict' and next_grade:
                        item['aboveGrade'] = True
                        advanced_picked = True
                    picked.append(item)
                    seen_ids.add(item_id)
                    seen_prompts.add(prompt)
                    seen_topics.add(topic_key)
        if not automatic and len(picked) < count:
            label = _LABELS[block] + (f' (компания «{company}»)' if company_filter else '')
            shortages.append(f'{label} — нужно {count}, доступно {len(picked)}')
        if block == 'theory':
            by_topic: dict[str, list[dict]] = {}
            for item in picked:
                group_topic = _normalized(item['topic']) or item['id']
                by_topic.setdefault(group_topic, []).append(item)
            picked = [item for group in by_topic.values() for item in group]
        result.extend(picked)

    if vacancy_topics:
        missing = [topic for topic in vacancy_topics if topic not in seen_topics]
        if missing:
            if prepare_rubric is not None:
                raise HTTPException(422, 'Пока нет вопросов с проверенными критериями по темам: ' + ', '.join(missing) + '.')
            raise HTTPException(422, 'В банке пока нет вопросов с разбором по темам: ' + ', '.join(missing) + '.')
    if automatic and not result:
        if diagnostic:
            raise HTTPException(422, 'По выбранному стеку и грейду пока нет вопросов с разбором для диагностики.')
        if prepare_rubric is not None:
            raise HTTPException(422, f'По теме «{topic}» пока нет вопросов с проверенными критериями.')
        if focused:
            raise HTTPException(422, f'В теме «{topic}» пока нет вопросов банка с подходящим разбором.')
        raise HTTPException(422, 'По выбранным настройкам пока нет материалов для собеседования.')
    if shortages:
        details = '. '.join(shortages)
        raise HTTPException(
            422, f'Для стека «{stack}» ({grade}) не хватает материалов. {details}. '
                 'Уменьши число заданий в этих блоках или измени настройки.',
        )
    return result
