import json
import re
import unicodedata
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit


_DATA = json.loads((Path(__file__).resolve().parents[1] / 'shared' / 'learning-resources.json').read_bytes())
_WEB_TOPICS = frozenset(_DATA['webTopics'])


def _normalize(value: str) -> str:
    return ' '.join(unicodedata.normalize('NFKC', value.lower()).replace('ё', 'е').split())


_ALIASES = {
    key: re.compile(r'(?<!\w)(?:' + '|'.join(re.escape(_normalize(alias)) for alias in aliases) + r')(?!\w)')
    for key, aliases in _DATA['aliases'].items()
}
_TOPIC_TERMS = {key: frozenset(map(_normalize, aliases)) for key, aliases in _DATA['aliases'].items()}
_REQUIREMENT_PREFIX = re.compile(r'^(?:знание(?: основ)?|понимание(?: основ)?|владение|'
                                 r'опыт (?:работы с|использования)|умение работать с) ')


def _topic_allowed(key: str, stack: str) -> bool:
    return stack == 'ios' or key in _WEB_TOPICS


def reusable_study_term(title: str, quote: str, stack: str) -> str | None:
    punctuation = ' \t.,:;•—…«»"'
    name = _REQUIREMENT_PREFIX.sub('', _normalize(title).strip(punctuation)).strip(punctuation)
    source = _REQUIREMENT_PREFIX.sub('', _normalize(quote).strip(punctuation)).strip(punctuation)
    if name != source:
        return None
    # Алиасы сгруппированы по источникам. ARC и weak ведут к одной документации,
    # но им нужны отдельные разборы, поэтому ключом служит сам термин.
    bank_topic = _DATA['bankTopics'].get(name)
    if bank_topic and _topic_allowed(bank_topic, stack):
        return name
    return name if any(key != 'behavioral' and _topic_allowed(key, stack) and name in terms
                       for key, terms in _TOPIC_TERMS.items()) else None


def _resources(key: str, stack: str) -> list[dict]:
    return [resource for resource in _DATA['catalog'].get(key, ())
            if not resource.get('stacks') or stack in resource['stacks']]


def has_reading_materials(title: str, quote: str, stack: str = 'ios') -> bool:
    name = _normalize(title)
    text = _normalize(quote)
    topic = next((key for key, pattern in _ALIASES.items()
                  if key != 'behavioral' and _topic_allowed(key, stack) and pattern.search(name)), None)
    if topic is None:
        topic = next((key for key, pattern in _ALIASES.items()
                      if key not in ('swift', 'behavioral') and _topic_allowed(key, stack) and pattern.search(text)), None)
    if topic is None:
        return False
    return any(stack != 'ios' or resource['language'] == 'ru' for resource in _resources(topic, stack))


def bank_topic_id(name: str) -> str:
    key = _normalize(name)
    return _DATA['bankTopics'].get(key) or 'topic_' + sha256(key.encode()).hexdigest()[:16]


def catalog_for_plan(titles_by_topic: dict[str, list[str]], stack: str = 'ios') -> list[dict]:
    catalog: dict[str, dict] = {}
    for topic_id, titles in titles_by_topic.items():
        text = _normalize(' '.join(titles))
        specific = [key for key, pattern in _ALIASES.items()
                    if key not in ('behavioral', 'swift') and pattern.search(text)]
        for key in dict.fromkeys([topic_id, *specific]):
            if not _topic_allowed(key, stack):
                continue
            for resource in _resources(key, stack):
                url = resource['url']
                parsed = urlsplit(url)
                if parsed.scheme != 'https' or not parsed.hostname:
                    continue
                entry = catalog.setdefault(url, {'id': 'resource_' + sha256(url.encode()).hexdigest()[:16],
                                                  'title': resource['title'], 'url': url, 'topic_ids': []})
                if topic_id not in entry['topic_ids']:
                    entry['topic_ids'].append(topic_id)
    return list(catalog.values())
