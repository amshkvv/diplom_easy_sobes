"""Подготовить варианты для каталога вне запуска тренировки."""

import argparse
import json
import sys
from pathlib import Path

from fastapi import HTTPException

from database import SessionLocal
from interview_examples import atomic_destination
from training_quiz import (
    BLOCKS, DECK_DIRECTORY, QuizCard, _cache_keys, _save_cache, bundled_cards,
    generate_cards, match_cards, public_sources, stored_cards,
)


def _freeze(stack: str, paths: list[Path], sources: dict[str, dict]) -> int:
    ready = bundled_cards(stack)
    keys = _cache_keys(stack, sources)
    source_keys = {card.key: digest for digest, card in ready.items()}
    for path in paths:
        for raw in json.loads(path.read_text(encoding='utf-8')):
            card = QuizCard.model_validate(raw)
            if card.key not in keys:
                raise ValueError(f'В общем каталоге нет материала {card.key}')
            old_digest = source_keys.get(card.key)
            if old_digest:
                ready.pop(old_digest, None)
            digest = keys[card.key]
            ready[digest] = card
            source_keys[card.key] = digest
    with atomic_destination(DECK_DIRECTORY / f'{stack}.json') as staged:
        rows = [{'digest': digest, 'card': card.model_dump()} for digest, card in
                sorted(ready.items(), key=lambda entry: entry[1].key)]
        staged.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return len(ready)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--stack', default='ios')
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--dry-run', action='store_true', help='Проверить покрытие без вызовов модели.')
    action.add_argument('--seed', type=Path, action='append', help='Добавить отредактированный JSON в готовый набор.')
    parser.add_argument('--limit', type=int, help='Максимум материалов за запуск.')
    parser.add_argument('--kind', choices=sorted(BLOCKS))
    parser.add_argument('--after', help='Начать после указанного ключа вида question:ID.')
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error('--limit должен быть положительным числом.')

    with SessionLocal() as db:
        sources = public_sources(db, args.stack)
    if args.seed:
        print(f'Готовых карточек в поставке: {_freeze(args.stack, args.seed, sources)}.')
        return 0

    prepared = bundled_cards(args.stack) | stored_cards()
    keys = _cache_keys(args.stack, sources)
    ready = match_cards(keys, prepared)
    pending = [key for key in sorted(sources) if key not in ready
               and (args.kind is None or key.startswith(args.kind + ':'))
               and (args.after is None or key > args.after)]
    selected = pending[:args.limit]
    print(f'{args.stack}: готово {len(ready)} из {len(sources)}. В этом запуске: {len(selected)}.', flush=True)
    if args.dry_run:
        return 0

    missing = 0
    for start in range(0, len(selected), 5):
        names = selected[start:start + 5]
        try:
            cards = generate_cards(args.stack, {key: sources[key] for key in names})
        except HTTPException as error:
            print(f'Остановлено на {names[0]}: {error.detail}', file=sys.stderr)
            return 1
        _save_cache(keys, cards)
        missed = [key for key in names if key not in cards]
        missing += len(missed)
        print(f'Итог пакета: {len(cards)}/{len(names)}. Последний ключ: {names[-1]}.', flush=True)
        if missed:
            print('Требуют проверки: ' + ', '.join(missed), file=sys.stderr)
    return int(missing > 0)


if __name__ == '__main__':
    raise SystemExit(main())
