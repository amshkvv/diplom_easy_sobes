from dataclasses import dataclass, replace


@dataclass(frozen=True)
class InterviewProfile:
    max_followups: int
    vague_answer: str
    hint_policy: str
    pressure_moves: tuple[str, ...]
    tone: str
    advance_when: float


PROFILES = {
    'easy': InterviewProfile(
        3, 'Попроси назвать первый шаг на простом примере.', 'after_stuck',
        ('mechanism', 'edge_case'), 'Доброжелательно и спокойно.', .60,
    ),
    'standard': InterviewProfile(
        2, 'Попроси конкретный пример или способ проверки.', 'on_request',
        ('mechanism', 'edge_case', 'change_condition'), 'Спокойно и по делу.', .70,
    ),
    'strict': InterviewProfile(
        2, 'Попроси обосновать утверждение конкретным наблюдением.', 'on_request',
        ('change_condition', 'counterexample', 'tradeoff'), 'Сдержанно и требовательно.', .80,
    ),
}


def sustained_strong_answers(answers: list[dict]) -> bool:
    return len(answers) >= 2 and all(
        entry['score'] >= 85 and not entry.get('usedHint') and not entry.get('ungraded')
        for entry in answers[-2:]
    )


def profile_for(level: str, *, raised_pressure: bool = False) -> InterviewProfile:
    profile = PROFILES[level]
    if not raised_pressure:
        return profile
    return replace(
        profile,
        pressure_moves=('change_condition', 'counterexample', 'tradeoff'),
        advance_when=min(.90, profile.advance_when + .10),
    )
