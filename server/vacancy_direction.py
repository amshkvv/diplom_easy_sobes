import re
from typing import Literal


VacancyStack = Literal['ios', 'frontend', 'backend']
DEFAULT_STACK = 'ios'
STACK_NAMES = {'ios': 'iOS', 'frontend': 'Frontend', 'backend': 'Backend'}

_ROLE = {
    'ios': re.compile(r'\b(?:ios|айос)\b', re.IGNORECASE),
    'frontend': re.compile(r'\b(?:front[ -]?end|фронт[ -]?енд|фронт[ -]?энд|фронтенд|фронтендер)\b', re.IGNORECASE),
    'backend': re.compile(r'\b(?:back[ -]?end|б[эе]к[ -]?[эе]нд|серверн\w+ разработ\w+)\b', re.IGNORECASE),
}
_DEVELOPER = r'(?:developer|разработчик(?:а|ом)?|инженер(?:а|ом)?)'


def _title_pattern(technologies: str) -> re.Pattern:
    tech = rf'(?:{technologies})'
    return re.compile(
        rf'(?<!\w){tech}\s*[-–—]?\s*{_DEVELOPER}\b|'
        rf'\b{_DEVELOPER}[\s(/–—-]+(?:(?:на|по)\s+)?{tech}(?!\w)',
        re.IGNORECASE,
    )


_BACKEND_TITLE = _title_pattern(r'go(?:lang)?|python|java|node\.js|c#|\.net')
_FRONTEND_TITLE = _title_pattern(r'javascript|typescript|react|angular|vue(?:\.js)?|nuxt')


def detect_stack(title: str | None, text: str) -> VacancyStack:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for value in (title or '', *(line[:250] for line in lines[:3])):
        roles = [stack for stack, pattern in _ROLE.items() if pattern.search(value)]
        if len(roles) == 1:
            return roles[0]
        if not roles and _FRONTEND_TITLE.search(value):
            return 'frontend'
        if not roles and _BACKEND_TITLE.search(value):
            return 'backend'
    return DEFAULT_STACK
