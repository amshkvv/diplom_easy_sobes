"""Пакетная генерация и независимая проверка мастер-рубрик."""

import argparse
import hashlib
import json
import os
import shlex
import sys
from collections import Counter
from functools import cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

import interview_materials as materials
import interview_rubrics as rubrics
from database import SessionLocal
from interview_rubrics import InterviewRubric, InterviewRubricAudit, RubricKey
from models import now_ms


DEFAULT_AUDITOR_MODEL = 'anthropic/claude-sonnet-5-5'
CatalogEntry = tuple[RubricKey, dict]


class InvalidRubricAudit(ValueError):
    pass


class AuditIssue(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

    code: Literal['unsupported', 'duplicate', 'uncheckable', 'missing_grounding']
    item_id: Annotated[int, Field(ge=1, le=9)] | None
    detail: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class AuditResult(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

    issues: list[AuditIssue] = Field(max_length=37)


AUDITOR_PROMPT = rubrics.DATA_RULES + """
Независимо проверь все пункты мастер-рубрики по условию, коду, диффу и доступному эталону.
Для каждого замечания укажи номер пункта item_id. Укажи null для проблемы всей рубрики.
Используй unsupported для технической ошибки или скрытого требования, duplicate для
повтора смысла (укажи в detail номер другого пункта), uncheckable для расплывчатого или
составного критерия, missing_grounding для факта без опоры на материал. Цитата сама по себе
не доказывает вывод. Проверь, что она действительно помогает его обосновать. При пустом
эталоне оценивай выводы из условия и кода. Для теории допустимы общепринятые технические
факты о явно названном понятии. Отсутствие эталона само по себе не считается замечанием.
Если обнаружил проблему, опиши, что в материале её выявляет или чего в материале не хватает.
Верни пустой issues только если каждый пункт прошёл проверку.
"""


def catalog_entries(db: Session) -> list[CatalogEntry]:
    try:
        stacks = set(materials.STACK_SLUGS)
        for manifest in (materials.BANK_MANIFEST, materials.REVIEW_MANIFEST):
            stacks.update(entry['stack'] for entry in materials._read_json(manifest))

        entries = []
        for stack in sorted(stacks):
            pools = materials._candidates(db, stack, set(materials._BLOCKS.values()))
            shards: dict = {}
            for block, kind in sorted(materials._BLOCKS.items()):
                for item_id, candidate in sorted(pools[kind].items()):
                    snapshot = materials._snapshot(block, item_id, candidate)
                    if snapshot is None:
                        snapshot = {'kind': block, 'id': item_id}
                    else:
                        reference = materials._reference(stack, item_id, candidate, shards)
                        # Для одного материала live и batch должны хешировать один снимок.
                        size = len(materials._json_text(snapshot))
                        if (len(reference) <= materials._REFERENCE_LIMIT
                                and size + len(materials._json_text(reference)) - 2 <= materials._MATERIAL_LIMIT):
                            snapshot['reference'] = reference
                    entries.append(rubrics.rubric_source(stack, snapshot))
        return entries
    finally:
        db.rollback()


def _audit(key: RubricKey, source: dict, items: list[dict], model: str) -> dict:
    from interview_llm import ask_json

    result = ask_json(
        AUDITOR_PROMPT, {'stack': key.stack, 'material': source, 'items': items},
        AuditResult, 'interview_rubric_audit', temperature=0.0, model=model,
    )
    ids = {item['id'] for item in items}
    if any(issue.item_id is not None and issue.item_id not in ids for issue in result.issues):
        raise InvalidRubricAudit('Аудитор сослался на отсутствующий пункт.')
    return {'model': model, 'audited_at': now_ms(), **result.model_dump()}


def _load_checks(db: Session, model: str) -> dict[RubricKey, tuple[dict | None, dict | None]]:
    try:
        rows = db.scalars(select(InterviewRubricAudit).where(
            InterviewRubricAudit.version == rubrics.RUBRIC_VERSION,
            InterviewRubricAudit.auditor_model == model,
        ))
        return {
            RubricKey(row.stack, row.kind, row.material_id, row.source_hash, row.version): (row.audit, row.failure)
            for row in rows
        }
    finally:
        db.rollback()


def _store_check(db: Session, key: RubricKey, model: str, audit: dict | None, failure: dict | None):
    values = dict(audit=audit, failure=failure)
    statement = rubrics.conflict_insert(db, InterviewRubricAudit).values(
        **key._asdict(), auditor_model=model, **values,
    )
    # Успешный ответ аудитора остаётся неизменным при повторе или параллельном запуске.
    try:
        db.execute(statement.on_conflict_do_update(
            index_elements=[*RubricKey._fields, 'auditor_model'], set_=values,
            where=InterviewRubricAudit.audit.is_(None),
        ))
        db.commit()
        row = db.get(InterviewRubricAudit, {**key._asdict(), 'auditor_model': model})
        return row.audit, row.failure
    finally:
        db.rollback()


def verify_rubric(db: Session, stack: str, material: dict) -> None:
    key, source = rubrics.rubric_source(stack, material)
    model = os.getenv('INTERVIEW_AUDITOR_MODEL') or DEFAULT_AUDITOR_MODEL
    try:
        rubric = db.get(InterviewRubric, key)
        if rubric is None:
            raise rubrics.GroundingError('Снимок мастер-рубрики отсутствует.')
        if rubric.human_review is not None:
            return
        items = rubric.items
        stored = db.get(InterviewRubricAudit, {**key._asdict(), 'auditor_model': model})
        audit = stored.audit if stored is not None else None
    finally:
        db.rollback()
    if audit is None:
        result = _audit(key, source, items, model)
        audit, _ = _store_check(db, key, model, result, None)
    if audit['issues']:
        raise rubrics.GroundingError('В критериях есть замечания аудитора.')


def cached_theory_rubrics(db: Session, stack: str) -> dict[RubricKey, list[dict] | None]:
    master, audit = InterviewRubric, InterviewRubricAudit
    model = os.getenv('INTERVIEW_AUDITOR_MODEL') or DEFAULT_AUDITOR_MODEL
    rows = db.execute(select(master.material_id, master.source_hash, master.items, master.human_review, audit.audit)
                      .outerjoin(audit, and_(audit.auditor_model == model, *(
                          getattr(audit, field) == getattr(master, field) for field in RubricKey._fields
                      )))
                      .where(master.stack == stack, master.kind == 'theory', master.version == rubrics.RUBRIC_VERSION,
                             or_(master.human_review.is_not(None), audit.audit.is_not(None))))
    stored = {RubricKey(stack, 'theory', item_id, source_hash, rubrics.RUBRIC_VERSION):
            [{field: item[field] for field in rubrics._ITEM_FIELDS} for item in items]
            if review is not None or not record['issues'] else None
            for item_id, source_hash, items, review, record in rows}
    # Рубрики в комплекте уже проверены. Старый автогенератор для того же вопроса
    # мог предложить другой набор и получить замечания, поэтому он их не заменяет.
    return stored | bundled_theory_rubrics(stack)


@cache
def bundled_theory_rubrics(stack: str) -> dict[RubricKey, list[dict]]:
    path = Path(__file__).parent / 'interview_data' / 'rubrics' / f'{stack}.json'
    try:
        deck = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    if deck['version'] != rubrics.RUBRIC_VERSION:
        return {}
    result = {}
    for entry in deck['rubrics']:
        audit = entry.get('audit', {})
        if entry.get('provenance') != 'editorial_reference' and (not audit.get('model') or audit.get('issues')):
            continue
        key = RubricKey(stack, 'theory', entry['materialId'], entry['sourceHash'], deck['version'])
        try:
            draft = rubrics.RubricDraft.model_validate({'items': entry['items']})
        except ValidationError:
            # Дефект одной записи не блокирует остальные темы.
            continue
        result[key] = [
            {'id': index, 'text': item.text, 'depth': item.depth, 'weight': item.weight}
            for index, item in enumerate(draft.items, 1)
        ]
    return result


def _retry(call, retries: int):
    for attempt in range(retries + 1):
        try:
            return call()
        except (SQLAlchemyError, ImportError):
            raise
        except Exception:
            if attempt == retries:
                raise


def _failure(stage: str, error: Exception) -> dict:
    code = 'missing_grounding' if isinstance(error, rubrics.GroundingError) else f'{stage}_error'
    detail = type(error).__name__
    if isinstance(error, rubrics.GroundingError):
        detail = str(error)
    elif isinstance(error, ValidationError):
        detail = ', '.join(
            f'{".".join(map(str, issue["loc"])) or "ответ"} ({issue["type"]})'
            for issue in error.errors(include_url=False, include_context=False, include_input=False)
        )[:500]
    elif stage == 'audit' and type(error) is ValueError:
        detail = 'Аудитор вернул некорректный результат.'
    return {'code': code, 'detail': detail, 'failed_at': now_ms()}


def _status(audit: dict | None, failure: dict | None) -> str:
    if audit is not None:
        return 'flagged' if audit['issues'] else 'audited'
    return failure['code'] if failure is not None else 'pending'


def review_report(db: Session, entries: list[CatalogEntry], model: str) -> dict:
    checks = _load_checks(db, model)
    theory = [entry for entry in entries if entry[0].kind == 'theory']
    practice = [entry for entry in entries if entry[0].kind != 'theory']

    # Выборка стабильна даже при изменении текста выбранного вопроса.
    def sample_order(entry: CatalogEntry):
        key = entry[0]
        return hashlib.sha256(json.dumps(key[:3], ensure_ascii=False).encode()).hexdigest(), key

    sample = sorted(theory, key=sample_order)[:100]
    included = {key for key, _ in [*sample, *practice]}
    masters = {}
    try:
        rows = db.scalars(select(InterviewRubric).where(InterviewRubric.version == rubrics.RUBRIC_VERSION))
        for row in rows:
            key = RubricKey(row.stack, row.kind, row.material_id, row.source_hash, row.version)
            if key in included:
                masters[key] = (row.items, row.human_review)
    finally:
        db.rollback()

    def row_view(key: RubricKey, source: dict) -> dict:
        items, human_review = masters.get(key, (None, None))
        audit, failure = checks.get(key, (None, None))
        if audit is None and (problem := rubrics.source_problem(source)):
            failure = {'code': 'missing_grounding', 'detail': problem}
        return {
            'key': key._asdict(), 'material': source, 'items': items, 'human_review': human_review,
            'status': _status(audit, failure), 'audit': audit, 'failure': failure,
        }

    counts: Counter = Counter()
    outside_sample = []
    for key, source in sorted(entries):
        view = row_view(key, source)
        status = view['status']
        counts[status] += 1
        if key not in included and status not in ('pending', 'audited'):
            outside_sample.append({name: view[name] for name in ('key', 'status', 'audit', 'failure')})

    return {
        'auditor_model': model,
        'counts': dict(counts),
        'theory': [row_view(key, source) for key, source in sorted(sample)],
        'practice': [row_view(key, source) for key, source in sorted(practice)],
        'issues_outside_sample': outside_sample,
    }


def _mark_reviewed(db: Session, key: RubricKey, reviewer: str, note: str) -> dict | None:
    try:
        db.execute(update(InterviewRubric).filter_by(**key._asdict()).where(
            InterviewRubric.human_review.is_(None),
        ).values(human_review={'reviewer': reviewer, 'note': note, 'reviewed_at': now_ms()}))
        db.commit()
        row = db.get(InterviewRubric, key)
        return row.human_review if row is not None else None
    finally:
        db.rollback()


def _run_batch(db: Session, entries: list[CatalogEntry], args, model: str) -> int:
    checks = _load_checks(db, model)
    pending = [
        (key, source) for key, source in entries
        if (args.after is None or key[:3] > tuple(args.after))
        and checks.get(key, (None, None))[0] is None
    ]
    ready = [(key, source) for key, source in pending if rubrics.source_problem(source) is None]
    selected = ready[:args.limit]
    print(
        f'Аудитор: {model}. Материалов: {len(entries)}. Ожидают: {len(pending)}. '
        f'Без пригодного снимка: {len(pending) - len(ready)}. В этом запуске: {len(selected)}.',
        file=sys.stderr,
    )
    if args.dry_run:
        return 0

    failed = 0
    flagged = 0
    for number, (key, source) in enumerate(selected, 1):
        cursor = shlex.join(key[:3])
        print(f'[{number}/{len(selected)}] {cursor}', file=sys.stderr, flush=True)
        stage = 'generation'
        try:
            items = _retry(lambda: rubrics.get_or_create_master(db, key, source), args.retries)
            stage = 'audit'
            audit = _retry(lambda: _audit(key, source, items, model), args.retries)
            failure = None
        except (SQLAlchemyError, ImportError):
            raise
        except Exception as error:
            audit, failure = None, _failure(stage, error)
        audit, failure = _store_check(db, key, model, audit, failure)
        status = _status(audit, failure)
        failed += failure is not None
        flagged += status == 'flagged'
        detail = f' ({json.dumps(failure["detail"], ensure_ascii=False)})' if failure is not None else ''
        print(f'  {status}{detail}', file=sys.stderr, flush=True)
    print(f'Обработано: {len(selected)}. С замечаниями: {flagged}. Ошибок: {failed}.', file=sys.stderr)
    return int(failed > 0)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--dry-run', action='store_true', help='Посчитать объём без записи и вызовов модели.')
    mode.add_argument('--report', action='store_true', help='Выгрузить JSON для проверки без вызовов модели.')
    mode.add_argument('--mark-reviewed', nargs=5, metavar=('STACK', 'KIND', 'ID', 'HASH', 'VERSION'),
                      help='Записать ручную проверку указанного снимка.')
    parser.add_argument('--reviewer', help='Имя проверяющего для --mark-reviewed.')
    parser.add_argument('--note', default='', help='Комментарий проверяющего.')
    parser.add_argument('--auditor-model', help=f'Переопределяет INTERVIEW_AUDITOR_MODEL ({DEFAULT_AUDITOR_MODEL} по умолчанию).')
    parser.add_argument('--limit', type=int, help='Максимум материалов с незавершённым аудитом за запуск.')
    parser.add_argument('--after', nargs=3, metavar=('STACK', 'KIND', 'ID'),
                        help='Продолжить после указанного материала. Ошибки можно повторить без --after.')
    parser.add_argument('--retries', type=int, choices=range(4), default=0,
                        help='Число дополнительных попыток для каждого этапа.')
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error('--limit должен быть положительным.')
    model = (args.auditor_model or os.getenv('INTERVIEW_AUDITOR_MODEL') or DEFAULT_AUDITOR_MODEL).strip()
    if not model or len(model) > 200:
        parser.error('Имя модели аудитора должно содержать от 1 до 200 символов.')

    with SessionLocal() as db:
        if args.mark_reviewed:
            reviewer = (args.reviewer or '').strip()
            if not reviewer:
                parser.error('Для --mark-reviewed укажи --reviewer.')
            stack, kind, material_id, digest, version = args.mark_reviewed
            try:
                key = RubricKey(stack, kind, material_id, digest, int(version))
            except ValueError:
                parser.error('VERSION должна быть целым числом.')
            review = _mark_reviewed(db, key, reviewer, args.note.strip())
            if review is None:
                print('Мастер-рубрика с таким ключом не найдена.', file=sys.stderr)
                return 1
            print(json.dumps(review, ensure_ascii=False))
            return 0

        entries = catalog_entries(db)
        if args.report:
            print(json.dumps(review_report(db, entries, model), ensure_ascii=False, indent=2))
            return 0
        return _run_batch(db, entries, args, model)


if __name__ == '__main__':
    raise SystemExit(main())
