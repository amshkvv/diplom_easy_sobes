"""Сопоставление требований с доказательствами сохранённой диагностики."""
from collections import defaultdict


def latest_diagnostic(db, user_id, stack):
    from learner_intake import latest_session

    session = latest_session(db, user_id, stack)
    return session.settings['intakeResult'] if session else None


def criteria_for_term(topics, level, term):
    from vacancy_preparation import mentions, normalized

    matches = {}
    for topic in topics:
        by_level = next((entry for entry in topic['levels'] if entry['grade'] == level), None)
        if by_level is None:
            continue
        required = [criterion for criterion in by_level['criteria'] if criterion['required']]
        label = normalized(topic['label'])
        aliases = {normalized(name) for name in topic.get('aliases', [])}
        if term == label or term == normalized(topic.get('id', '')):
            selected = required
        else:
            selected = [item for item in by_level['criteria'] if mentions(normalized(item['text']), term)]
            if term in aliases and not selected:
                selected = required
        for item in selected:
            matches[item['id']] = item
    return matches


def match_requirements(profile, requirements, grade):
    from vacancy_preparation import mentions, normalized, NO_EXPERIENCE, RESUME_CLAUSE

    topics = profile['diagnostic']['topics']
    resume = profile.get('resume') or {}
    fields = [resume.get('role', ''), resume.get('summary', ''), *resume.get('skills', []),
              *(bullet for job in resume.get('experience', []) for bullet in job.get('bullets', []))]
    fragments = [normalized(piece) for field in fields for piece in RESUME_CLAUSE.split(field)
                 if piece.strip() and not NO_EXPERIENCE.search(normalized(piece))]
    results = []
    for req in requirements:
        terms = {normalized(term) for term in req.get('terms', []) if term.strip()} or {normalized(req['title'])}
        # Извлечение добавляет заголовок вместе с технологиями из него.
        title = normalized(req['title'])
        if len(terms) > 1 and title in terms and any(mentions(title, term) for term in terms - {title}):
            terms.remove(title)
        criteria = {}
        complete_mapping = True
        for term in sorted(terms):
            matching = criteria_for_term(topics, 'Junior' if grade == 'Intern' else grade, term)
            if not matching:
                complete_mapping = False
            criteria.update(matching)
        confirmed = [c for c in criteria.values() if c['status'] == 'confirmed' and c.get('quote')]
        confirmed_ids = {c['id'] for c in confirmed}
        missing = [c for c in criteria.values() if c['id'] not in confirmed_ids]
        weak = [c for c in missing if c['status'] in {'partial', 'unconfirmed', 'skipped', 'contradiction'}]
        status = 'not_assessed'
        if weak:
            status = 'weak'
        elif confirmed and not missing and complete_mapping:
            status = 'confirmed'
        results.append({
            'id': req['id'], 'title': req['title'], 'priority': req.get('priority', 'required'),
            'status': status, 'grade': grade if status != 'not_assessed' else None,
            'resumeMatch': any(mentions(piece, term) for piece in fragments for term in terms),
            'criterionIds': list(criteria), 'missingCriterionIds': [c['id'] for c in missing],
            'weakCriteria': [c['text'] for c in weak],
            'evidence': [{'criterionId': c['id'], 'text': c['text'], 'quote': c['quote'],
                          'questionId': c['questionId']} for c in confirmed],
        })
    return results


def plan_topics(row, profile):
    from vacancy_preparation import normalized

    if not profile:
        return {}
    matches = match_requirements(profile, row.requirements, row.grade)
    grouped = defaultdict(list)
    for req, result in zip(row.requirements, matches):
        if req.get('topic'):
            grouped[normalized(req['topic'])].append(result)
    topics = {}
    for topic, items in grouped.items():
        required = [item for item in items if item['priority'] == 'required'] or items
        statuses = {item['status'] for item in required}
        if statuses == {'confirmed'}:
            status = 'ok'
        elif 'weak' in statuses:
            status = 'weak'
        elif any(item['criterionIds'] for item in required):
            status = 'not_assessed'
        else:
            continue
        topics[topic] = {
            'status': status, 'grade': row.grade, 'source': 'learner',
            'covered': list(dict.fromkeys(point['text'] for item in required for point in item['evidence'])),
            'missing': list(dict.fromkeys(text for item in required for text in item['weakCriteria'])),
            'completedAt': profile.get('completedAt', 0),
        }
    return topics
