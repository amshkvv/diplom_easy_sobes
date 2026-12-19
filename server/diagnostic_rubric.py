"""Frozen iOS diagnostic cards and deterministic, criterion-based grade decisions."""
import json
from collections import defaultdict
from pathlib import Path


_SOURCE = Path(__file__).with_name('interview_data') / 'diagnostic_ios.json'


def make_snapshot(stack='ios'):
    if stack != 'ios':
        raise ValueError('Для выбранного стека нет рубрики.')
    return json.loads(_SOURCE.read_text(encoding='utf-8'))


def question_text(card):
    """Use the wording from this snapshot, including sessions started before the copy edit."""
    return card.get('candidatePrompt') or {'title': card['title'], 'body': card['body']}


def _normalized(value):
    return ''.join(ch.casefold() for ch in value if ch.isalnum())


def matching_topics(snapshot, skills):
    wanted = {_normalized(skill) for skill in skills if skill}
    return [t['id'] for t in snapshot['topics']
            if wanted.intersection(_normalized(alias) for alias in [t['id'], t['label'], *t['aliases']])]


def _mark(spec, answer, mark, malformed):
    missing = {'status': 'assessment_error', 'quote': None, 'score': None}
    if malformed:
        return missing
    if answer.get('reason') == 'skipped':
        return {'status': 'skipped', 'quote': None, 'score': 0}
    if not mark:
        return missing
    score, quote = mark.get('score'), mark.get('quote')
    if type(score) not in (int, float) or score not in (0, 0.5, 1):
        return missing
    replies = answer.get('replies', [])
    if quote is not None and (not isinstance(quote, str) or not quote.strip() or not any(quote in s for s in replies)):
        return missing
    if (score > 0 or mark.get('contradiction')) and not quote:
        return missing
    if mark.get('contradiction'):
        return {'status': 'contradiction', 'score': 0, 'quote': quote}
    if score == 1 and spec['requiresFollowup'] and not any(quote in s for s in replies[1:]):
        score = 0.5
    return {'status': {0: 'unconfirmed', 0.5: 'partial', 1: 'confirmed'}[score], 'score': score, 'quote': quote}


def _coverage(rows):
    return {'confirmed': sum(r['status'] == 'confirmed' for r in rows),
            'checked': sum(r['score'] is not None for r in rows), 'total': len(rows)}


def _status(rows):
    statuses = {r['status'] for r in rows}
    if statuses == {'confirmed'}:
        return 'confirmed'
    if 'contradiction' in statuses:
        return 'contradiction'
    if statuses & {'confirmed', 'partial'}:
        return 'partial'
    if statuses & {'unconfirmed', 'skipped'}:
        return 'unconfirmed'
    return 'assessment_error' if 'assessment_error' in statuses else 'not_checked'


def _criterion_record(card, spec):
    return {**spec, 'topicId': card['topicId'], 'topic': card['topic'], 'grade': card['level'],
            'kind': card['kind'], 'scope': card['scope'], 'questionId': card['id'],
            'bankId': card.get('bankId'), 'cardVersion': card['version'],
            'score': None, 'quote': None, 'status': 'not_checked'}


def calculate(snapshot, answers, claimed_skills=()):
    cards = {card['id']: card for card in snapshot['cards']}
    records = {spec['id']: _criterion_record(card, spec) for card in cards.values() for spec in card['rubric']}
    history, practice = [], []
    for answer in answers:
        card = cards.get(answer.get('questionId'))
        if not card:
            continue
        all_ids = {c['id'] for c in card['rubric']}
        ids = answer.get('criterionIds', list(all_ids))
        marks = {entry.get('id'): entry for entry in answer.get('criteria', [])}
        malformed = (answer.get('cardVersion') != card['version'] or not set(ids) <= all_ids
                     or not set(marks) <= set(ids) or len(marks) != len(answer.get('criteria', [])))
        results = []
        for spec in card['rubric']:
            key = spec['id']
            if key not in ids:
                continue
            row = {**_criterion_record(card, spec), **_mark(spec, answer, marks.get(key), malformed)}
            previous = records[key]
            if previous['status'] != 'confirmed' or row['status'] not in {'assessment_error', 'skipped'}:
                records[key] = {**row, 'attemptIndex': len(history)}
            results.append(row)
        replies = answer.get('replies') or []
        wording = answer.get('questionText') or question_text(card)
        entry = {'questionId': card['id'], 'cardVersion': card['version'], 'bankId': card.get('bankId'),
                 'kind': card['kind'], 'question': wording['title'], 'title': wording['title'], 'condition': wording['body'],
                 'topicId': card['topicId'], 'topic': card['topic'], 'grade': card['level'],
                 'replies': replies, 'answer': '\n\n'.join(replies), 'followups': answer.get('followups', []),
                 'criteria': results, 'validation': answer.get('validation', []), 'reason': answer.get('reason'),
                 'feedback': answer.get('feedback', '')}
        history.append(entry)
        if card['kind'] != 'theory':
            def cited(field):
                return [q for q in answer.get(field, []) if isinstance(q, str) and q and any(q in s for s in replies)]
            practice.append({**entry, 'codeExecuted': False, 'corrections': cited('corrections'), 'tests': cited('tests'),
                             'similarBankId': card.get('similarBankId'), 'similarKind': card.get('similarKind', 'live'),
                             'status': _status([c for c in results if c['required']])})
    criteria = list(records.values())
    grouped = defaultdict(list)
    for row in criteria:
        grouped[row['topicId'], row['grade']].append(row)
    topics, levels = [], []
    order = snapshot['levels']
    for definition in snapshot['topics']:
        topic_levels, depth = [], None
        for index, name in enumerate(order):
            rows = grouped[definition['id'], name]
            if not rows:
                continue
            required = [r for r in rows if r['required']]
            status = _status(required)
            if status == 'confirmed' and (not index or depth == order[index-1]):
                depth = name
            topic_levels.append({'grade': name, 'status': status, 'coverage': _coverage(required), 'criteria': rows})
        all_rows = [r for level in topic_levels for r in level['criteria']]
        topics.append({**definition, 'grade': depth, 'status': 'confirmed' if depth else _status(all_rows),
                       'levels': topic_levels, 'coverage': _coverage(all_rows)})
    grade = theory_grade = None
    for index, name in enumerate(order):
        must = [r for r in criteria if r['grade'] == name and r['required'] and r['scope'] == 'core']
        theory = [r for r in must if r['kind'] == 'theory']
        practical = [r for r in must if r['kind'] != 'theory']
        if _status(theory) == 'confirmed' and (not index or theory_grade == order[index-1]):
            theory_grade = name
        passed = (theory_grade == name and _status(practical) == 'confirmed'
                  and (not index or grade == order[index-1]))
        if passed:
            grade = name
        levels.append({'grade': name, 'passed': passed, 'theoryPassed': theory_grade == name,
                       'practicePassed': _status(practical) == 'confirmed', 'coverage': _coverage(must)})
    next_grade = order[0] if not grade else next(iter(order[order.index(grade)+1:]), None)
    blockers = [r for r in criteria if r['grade'] == next_grade and r['scope'] == 'core' and r['required']
                and r['status'] != 'confirmed']
    blocked_topics = list(dict.fromkeys(r['topicId'] for r in blockers))
    plan = []
    for tid in blocked_topics[:4]:
        rows = [r for r in blockers if r['topicId'] == tid]
        first = rows[0]
        task = next(c for c in cards.values() if c['kind'] != 'theory' and c['level'] == next_grade)
        plan.append({'topicId': tid, 'topic': first['topic'], 'grade': next_grade,
                     'criterionIds': [r['id'] for r in rows], 'criteria': [r['text'] for r in rows],
                     'theory': cards[first['questionId']]['reference']['text'],
                     'bankId': first['bankId'], 'kind': first['kind'], 'practice': question_text(task)['body'],
                     'practiceBankId': task['bankId'], 'practiceKind': task['kind'], 'completion': ' '.join(r['text'] for r in rows)})
    claimed = set(matching_topics(snapshot, claimed_skills))
    technologies = []
    for topic in topics:
        relevant = [r for r in criteria if r['topicId'] == topic['id'] and r['score'] is not None]
        if topic['scope'] == 'core' and topic['id'] not in claimed:
            continue
        status = topic['status']
        if not relevant and topic['scope'] == 'claimed' and topic['id'] not in claimed and status == 'not_checked':
            status = 'not_claimed'
        technologies.append({'name': topic['label'], 'topicId': topic['id'], 'grade': topic['grade'],
                             'claimed': topic['id'] in claimed, 'status': status,
                             'quote': next((r['quote'] for r in relevant if r['quote']), None)})
    for skill in dict.fromkeys(claimed_skills):
        if not matching_topics(snapshot, [skill]):
            technologies.append({'name': skill, 'topicId': None, 'grade': None, 'claimed': True,
                                 'quote': None, 'status': 'not_checked'})
    return {'rubricVersion': snapshot['version'], 'grade': grade, 'theoryGrade': theory_grade, 'nextGrade': next_grade,
            'principal': snapshot['principal'], 'levels': levels, 'topics': topics, 'criteria': criteria,
            'strengths': [r for r in criteria if r['status'] == 'confirmed'], 'blockers': blockers,
            'coverage': _coverage([r for r in criteria if r['grade'] == next_grade and r['scope'] == 'core' and r['required']]),
            'improvements': [r for r in criteria if not r['required'] and r['status'] in {'partial','unconfirmed','contradiction'}],
            'practice': practice, 'technologies': technologies, 'plan': plan, 'history': history}
