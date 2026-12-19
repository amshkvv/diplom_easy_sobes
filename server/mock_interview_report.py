from collections import defaultdict
from math import ceil


BLOCK_LABELS = {'theory': 'Теория', 'live': 'Лайвкодинг', 'review': 'Код-ревью'}
LEVEL_LABELS = {'easy': 'Лайт', 'standard': 'Средний', 'strict': 'Строгий'}
THRESHOLDS = {'Intern': 45, 'Junior': 55, 'Middle': 65, 'Senior': 75, 'Principal': 85}


def mean_score(items: list[dict]) -> int | None:
    scores = [item['score'] for item in items if not item.get('ungraded')]
    return round(sum(scores) / len(scores)) if scores else None


def build_report(settings: dict, answers: list[dict], started_at: int, finished_at: int, *,
                 total_questions: int | None = None) -> dict:
    technical = [answer for answer in answers if answer.get('technical', True)]
    score = mean_score(technical)
    threshold = THRESHOLDS[settings['grade']]
    passed = score is not None and score >= threshold
    evaluated = [answer for answer in technical if not answer.get('ungraded')]
    company = settings.get('companyInterview')
    sections = {section['id']: section['title'] for section in company['sections']} if company else BLOCK_LABELS
    blocks, topics = defaultdict(list), defaultdict(list)
    for answer in answers:
        blocks[answer.get('sectionId', answer['kind'])].append(answer)
    for answer in technical:
        topics[answer['topic']].append(answer)

    strengths = list(dict.fromkeys(point for answer in evaluated for point in answer['covered']))[:5]
    gaps = list(dict.fromkeys(point for answer in evaluated for point in answer['missing']))[:5]
    if not gaps and any(answer['score'] < threshold for answer in evaluated):
        gaps = [answer['question'] for answer in evaluated if answer['score'] < threshold][:5]
    verdict = (f'Результат {score} из 100 при пороге {threshold} для {settings["grade"]}.'
               if evaluated else 'Нет заданий с оценкой.')
    if total_questions is not None and len(answers) < total_questions:
        verdict += f' Собеседование завершено досрочно. Пройдено {len(answers)} из {total_questions} заданий.'
    if evaluated and len(evaluated) < len(technical):
        verdict += f' Оценено технических заданий: {len(evaluated)} из {len(technical)}.' if company else (
            f' Оценено заданий: {len(evaluated)} из {len(technical)}.'
        )
    headline = 'Порог грейда пройден' if passed else 'Есть темы, которые стоит повторить'
    if not evaluated:
        headline = 'Нет заданий с оценкой'

    return {
        'score': score,
        'level': LEVEL_LABELS[settings['level']],
        'minutes': max(1, ceil((finished_at - started_at) / 60_000)),
        'headline': headline,
        'verdict': verdict,
        'blocks': [
            {'label': label, 'asked': len(blocks[kind]), 'score': mean_score(blocks[kind]),
             'passed': sum(item['score'] >= threshold for item in blocks[kind] if not item.get('ungraded'))}
            for kind, label in sections.items() if blocks.get(kind)
        ],
        'topics': [{'name': topic, 'score': topic_score} for topic, items in topics.items()
                   if (topic_score := mean_score(items)) is not None],
        'hintsUsed': sum(item['usedHint'] for item in answers),
        'questions': [{key: value for key, value in item.items() if key != 'kind'} for item in answers],
        **({'company': company['company']} if company else {}),
        **({'strengths': strengths} if strengths else {}),
        **({'gaps': gaps} if gaps else {}),
    }
