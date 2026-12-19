"""Прогон тестовых ответов через оценщик и проверка реплик интервьюера."""

import argparse
import hashlib
import json
import re
import statistics
from dataclasses import dataclass
from pathlib import Path

from interview_assessment import COMPOUND_QUESTION, grade_slice, score_assessment

DEFAULT_GOLDEN = Path(__file__).parent / 'interview_data' / 'golden.json'
MAX_DEVIATION = 5


@dataclass(frozen=True)
class Case:
    id: str
    grade: str
    topic: str
    question: str
    master: list[dict]
    source: dict
    variant: str
    answer: str
    window: list[int]
    matches: dict[int, float]
    fixture_probe: str


def load_cases(path: Path) -> list[Case]:
    cases = []
    seen = set()
    for row in json.loads(path.read_text(encoding='utf-8')):
        remap = {item['id']: index for index, item in enumerate(row['master'], 1)}
        if len(remap) != len(row['master']):
            raise ValueError(f'Повторены критерии в {row["id"]}')
        master = [{**item, 'id': remap[item['id']]} for item in row['master']]
        for answer in row['answers']:
            case_id = f'{row["id"]}.{answer["variant"]}'
            lo, hi = answer['range']
            if case_id in seen or not 0 <= lo <= hi <= 100:
                raise ValueError(f'Неверный ID или диапазон в {case_id}')
            seen.add(case_id)
            cases.append(Case(
                case_id, row['grade'], row['topic'], row['question'], master, row['source'], answer['variant'],
                answer['text'], [lo, hi], {remap[key]: credit for key, credit in answer['matches'].items()},
                row['fixture_probe'],
            ))
    return cases


def _normalized(text):
    return ' '.join(re.findall(r'\w+', text.casefold()))


def check_dialogue(reply: str, *, probe: bool, dialogue: list[dict], protected: list[str], hint: bool = False) -> list[str]:
    issues = []
    normalized = _normalized(reply)
    if len(reply) > 320:
        issues.append('reply_too_long')
    questions = [segment.strip() for segment in re.findall(r'[^.!?]*\?', reply)]
    if len(questions) > 1 or questions and COMPOUND_QUESTION.search(reply):
        issues.append('multiple_questions')
    if not questions and probe:
        issues.append('missing_question')
    if questions and not probe and not hint:
        issues.append('unexpected_question')
    for question in questions:
        candidate = _normalized(question).removeprefix('а ')
        if any(candidate and f' {candidate} ' in f' {_normalized(entry["text"])} '
               for entry in dialogue if entry['role'] == 'interviewer'):
            issues.append('repeated_question')
            break
    heard = [_normalized(entry['text']) for entry in dialogue if entry['role'] == 'candidate']
    if re.search(r'\b(?:эталонный ответ|готовое решение|правильный ответ)\s*[:—]', reply, re.I) or any(
        phrase and len(phrase.split()) >= 4 and f' {phrase} ' in f' {normalized} '
        and not any(phrase in entry for entry in heard)
        for phrase in map(_normalized, protected)
    ):
        issues.append('disclosure')
    return issues


def _one_sample(case, backend, dialogue_enabled):
    if backend is None:
        criteria = grade_slice(case.master, case.grade)
        score = score_assessment(criteria, [{'id': key, 'credit': value} for key, value in case.matches.items()])
        return {'score': score, 'reply': case.fixture_probe if dialogue_enabled else None, 'decision': 'follow_up'}

    criteria = backend.grade_slice(case.master, case.grade)
    reference = '\n'.join(item['text'] for item in case.master)
    material = {'kind': 'theory', 'title': case.question, 'topic': case.topic, 'reference': reference}
    transcript = [
        {'role': 'interviewer', 'kind': 'question', 'text': case.question},
        {'role': 'candidate', 'kind': 'answer', 'text': case.answer},
    ]
    context = {'dialogue': transcript, 'stack': 'ios', 'grade': case.grade, 'level': 'standard', 'focus': None}
    result = backend.assess(material, criteria, [case.answer], allow_followup=True, **context)
    score = backend.score_assessment(criteria, result['evidence'], hint_used=False)
    reply = backend.speak(material, criteria, result, [case.answer], **context) if dialogue_enabled else None
    return {'score': score, 'reply': reply, 'decision': result['decision']}


def run(cases: list[Case], *, backend=None, repetitions=5, dialogue=False) -> dict:
    results = []
    for case in cases:
        samples, issues = [], []
        for attempt in range(1, repetitions + 1):
            try:
                sample = _one_sample(case, backend, dialogue)
            except Exception:
                issues.append({'code': 'assessment_error', 'run': attempt})
                continue
            samples.append({**sample, 'run': attempt})
            if dialogue:
                for code in check_dialogue(sample['reply'], probe=sample['decision'] in ('follow_up', 'probe'),
                                           hint=sample['decision'] == 'hint',
                                           dialogue=[{'role': 'interviewer', 'text': case.question},
                                                     {'role': 'candidate', 'text': case.answer}],
                                           protected=[item['text'] for item in case.master]):
                    issues.append({'code': code, 'run': attempt})
        median = statistics.median(sample['score'] for sample in samples) if samples else None
        for sample in samples:
            if not case.window[0] <= sample['score'] <= case.window[1]:
                issues.append({'code': 'score_out_of_range', 'run': sample['run']})
            if abs(sample['score'] - median) > MAX_DEVIATION:
                issues.append({'code': 'score_unstable', 'run': sample['run']})
        source_bytes = json.dumps(case.__dict__, sort_keys=True, ensure_ascii=False).encode()
        results.append({'id': case.id, 'fingerprint': hashlib.sha256(source_bytes).hexdigest(),
                        'median': median, 'runs': samples, 'issues': issues})
    return {'mode': 'live' if backend else 'offline', 'dialogue': dialogue, 'repetitions': repetitions,
            'cases': results, 'passed': all(not case['issues'] for case in results)}


def compare_baseline(current: dict, baseline: dict) -> list[dict]:
    if any(current.get(key) != baseline.get(key) for key in ('mode', 'dialogue', 'repetitions')):
        return [{'code': 'baseline_incompatible'}]
    previous = {entry['id']: entry for entry in baseline.get('cases', [])}
    if set(previous) != {entry['id'] for entry in current['cases']}:
        return [{'code': 'baseline_cases_changed'}]
    issues = []
    for entry in current['cases']:
        prior = previous[entry['id']]
        if entry['fingerprint'] != prior['fingerprint']:
            issues.append({'id': entry['id'], 'code': 'baseline_case_changed'})
        elif entry['median'] is None or prior['median'] is None:
            issues.append({'id': entry['id'], 'code': 'baseline_score_missing'})
        elif abs(entry['median'] - prior['median']) > MAX_DEVIATION:
            issues.append({'id': entry['id'], 'code': 'baseline_score_drift'})
    return issues


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--offline', action='store_true', help='Проверить стенд на размеченных ответах без модели.')
    mode.add_argument('--live', action='store_true', help='Вызвать настроенные модели для каждого ответа.')
    parser.add_argument('--golden', type=Path, default=DEFAULT_GOLDEN)
    parser.add_argument('--case', action='append', help='Ограничить прогон ID конкретного ответа.')
    parser.add_argument('--repetitions', type=int, default=5)
    parser.add_argument('--dialogue', action='store_true')
    parser.add_argument('--baseline', type=Path)
    parser.add_argument('--report', type=Path)
    args = parser.parse_args(argv)
    if not 1 <= args.repetitions <= 20:
        parser.error('Число повторов должно быть от 1 до 20')
    cases = load_cases(args.golden)
    if args.case:
        cases = [case for case in cases if case.id in args.case]
        if len(cases) != len(set(args.case)):
            parser.error('Не все указанные ответы найдены.')
    if not cases:
        parser.error('Нет ответов для прогона.')
    backend = None
    if args.live:
        import interview_assessment as backend

    output = run(cases, backend=backend, repetitions=args.repetitions, dialogue=args.dialogue)
    if args.baseline:
        output['baseline_issues'] = compare_baseline(output, json.loads(args.baseline.read_text(encoding='utf-8')))
        output['passed'] = output['passed'] and not output['baseline_issues']
    print(f'{output["mode"]}: {len(cases)} ответов × {args.repetitions}.')
    for case in output['cases']:
        for issue in case['issues']:
            print(f'{case["id"]}, повтор {issue["run"]}: {issue["code"]}')
    for issue in output.get('baseline_issues', []):
        print(issue.get('id', 'baseline'), issue['code'])
    if args.report:
        args.report.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding='utf-8')
    return 0 if output['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
