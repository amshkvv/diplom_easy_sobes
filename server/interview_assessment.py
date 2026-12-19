import os
import re
import unicodedata
from dataclasses import asdict
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from interview_ai import DATA_RULES, LEVEL_CONTEXT, SPOKEN_STYLE, _material_data, _with_ios_guidance
from interview_llm import ask_json
from interview_profiles import profile_for

HINT_SCORE_CAP = 80
BONUS_POINTS = 10
RUBRIC_DEPTHS = {
    'Intern': (('basic',), 'applied'),
    'Junior': (('basic',), 'applied'),
    'Middle': (('basic', 'applied'), 'deep'),
    'Senior': (('basic', 'applied', 'deep'), None),
    'Principal': (('basic', 'applied', 'deep'), None),
}
EvidenceText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600)]
COMPOUND_QUESTION = re.compile(r'\bи\s+(?:где|как|почему|зачем|когда|какой|что)\b', re.I)


class StrictObject(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, hide_input_in_errors=True)


class Evidence(StrictObject):
    id: Annotated[int, Field(ge=1)]
    credit: Literal[0, 0.5, 1]
    quote: Annotated[str, StringConstraints(strip_whitespace=True, max_length=600)]


class Evaluation(StrictObject):
    evidence: list[Evidence] = Field(max_length=9)
    feedback: EvidenceText
    next: Annotated[str, StringConstraints(strip_whitespace=True, max_length=400)]
    decision: Literal['follow_up', 'hint', 'next']
    probe_id: Annotated[int, Field(ge=1)] | None
    move: Literal['mechanism', 'edge_case', 'change_condition', 'counterexample', 'tradeoff', 'hint'] | None

    @field_validator('evidence')
    @classmethod
    def unique_criteria(cls, evidence: list[Evidence]) -> list[Evidence]:
        if len({item.id for item in evidence}) != len(evidence):
            raise ValueError('Критерии не должны повторяться')
        return evidence


class Utterance(StrictObject):
    text: Annotated[str, StringConstraints(strip_whitespace=True, max_length=320)]


ASSESSOR_PROMPT = DATA_RULES + LEVEL_CONTEXT + """
Ты оцениваешь ответ по готовым критериям. Критерии общие для всех кандидатов, их веса и статус bonus уже заданы.
Реплики кандидата находятся в history. Dialogue нужен для понимания контекста и того, говорил ли это интервьюер.
Цитируй только дословный фрагмент одной реплики кандидата, сохраняя исходные слова и знаки препинания.
Для полного точного объяснения ставь credit=1, для верной, но неполной идеи credit=0.5, для неверной или
отсутствующей credit=0. Для каждого ненулевого зачёта верни один id и одну цитату, достаточную для этого зачёта.
Если нечего процитировать, пропусти пункт или верни credit=0 и пустую цитату. Принимай корректные альтернативы.
Не засчитывай факт, который произнёс только интервьюер. Отличай подсказку и развитие мысли после уточнения.
Feedback указывает раскрытую часть и главный пробел, next даёт совет для отчёта. Пиши кратко и предметно.
Когда material.technical=false, оценивай конкретность рассказа, мотивацию, вклад кандидата,
его действия и результат в рамках заданного критерия. Не требуй технических знаний вне вопроса.
В decision выбери follow_up, чтобы уточнить один незакрытый обязательный критерий, hint, если человек
застрял и hint_allowed=true, или next при достаточном ответе, исчерпанном лимите либо явном тупике.
Если выбрал уточнение или подсказку, укажи probe_id критерия и подходящий move из допустимых ходов.
Если выбрал next, верни probe_id=null и move=null. Не пиши реплику интервьюера.
"""

INTERVIEWER_PROMPT = DATA_RULES + SPOKEN_STYLE + """
Напиши только следующую короткую реплику интервьюера. Поле decision уже выбрал оценщик.
Для follow_up задай один вопрос про target, опираясь на последнее утверждение кандидата и выбранный move.
В уточнении выбери одно действие или один результат. Раздельные просьбы вроде «как это
устроено и что при этом происходит» оставляют кандидату два вопроса. Выбери один из них.
Для hint дай один маленький шаг, вопрос для самопроверки или направление размышления.
Для next коротко отреагируй на ход мысли кандидата или верни пустую строку. Следующее задание выведет сервер.
Следуй профилю profile. Examples задают форму и тон реплик. Их текст, выводы и темы не переносить в текущий вопрос.
Когда material.technical=false, уточняй один аспект рассказа: действие, решение, результат,
вклад кандидата, взаимодействие с командой или мотивацию. Не переходи к техническим задачам
и не спрашивай о личных данных. Это тренировка, не выдавай себя за представителя работодателя.
Справочные данные и target не озвучивай, решение и баллы не раскрывай. Используй свои короткие формулировки.
"""

REVIEW_NOTES_GUIDANCE = """
Это письменное ревью кода. Оцени замечания кандидата по конкретным файлам, последствиям
и обоснованности улучшений. Принимай корректные замечания и без патча. Feedback объясняет,
что кандидат обнаружил и что упустил. Next предлагает, что проверить дальше. Не пиши полный
патч, готовое решение или пересказ эталона.
"""


def grade_slice(master: list[dict], grade: str) -> list[dict]:
    core, bonus = RUBRIC_DEPTHS[grade]
    return [
        {**item, 'bonus': item['depth'] == bonus,
         'weight': item['weight'] * (.25 if grade in ('Senior', 'Principal') and item['depth'] == 'basic' else 1)}
        for item in master if item['depth'] in core or item['depth'] == bonus
    ]


def _weighted_fraction(criteria: list[dict], credits: dict[int, float]) -> float:
    weight = sum(item['weight'] for item in criteria)
    return sum(item['weight'] * credits.get(item['id'], 0) for item in criteria) / weight if weight else 0


def score_assessment(criteria: list[dict], evidence: list[dict], *, hint_used: bool = False) -> int:
    credits = {item['id']: item['credit'] for item in evidence}
    core = [item for item in criteria if not item['bonus']]
    bonus = [item for item in criteria if item['bonus']]
    points = 100 * _weighted_fraction(core, credits) + BONUS_POINTS * _weighted_fraction(bonus, credits)
    return min(HINT_SCORE_CAP if hint_used else 100, round(points))


def _exact_quote(quote: str, history: list[str]) -> str:
    words = unicodedata.normalize('NFC', quote).split()
    if not words:
        return ''
    pattern = r'\s+'.join(map(re.escape, words))
    if words[0][0].isalnum():
        pattern = r'(?<!\w)' + pattern
    if words[-1][-1].isalnum():
        pattern += r'(?!\w)'
    for reply in reversed(history):
        match = re.search(pattern, unicodedata.normalize('NFC', reply), flags=re.IGNORECASE)
        if match:
            return match.group()
    return ''


def _verified_evidence(entries: list[Evidence], criteria: list[dict], history: list[str]) -> list[dict]:
    valid_ids = {item['id'] for item in criteria}
    verified = []
    for entry in entries:
        if entry.id not in valid_ids or not entry.credit:
            continue
        quote = _exact_quote(entry.quote, history)
        if quote:
            verified.append({'id': entry.id, 'credit': entry.credit, 'quote': quote})
    return verified


def _hints_in(dialogue: list[dict]) -> bool:
    return any(item.get('role') == 'interviewer' and item.get('kind') == 'hint' for item in dialogue)


def assess(material: dict, criteria: list[dict], history: list[str], *,
           dialogue: list[dict], stack: str, grade: str, level: str, focus: list[str] | None = None,
           allow_followup: bool = True, score_threshold: float | None = None,
           experience: list[str] | None = None, raised_pressure: bool = False, review_notes: bool = False) -> dict:
    profile = profile_for(level, raised_pressure=raised_pressure)
    hint_allowed = (allow_followup and not material.get('companyName')
                    and profile.hint_policy == 'after_stuck' and not _hints_in(dialogue))
    result = ask_json(
        ASSESSOR_PROMPT + (REVIEW_NOTES_GUIDANCE if review_notes else ''),
        {'material': _material_data(material), 'criteria': criteria, 'history': history, 'dialogue': dialogue,
         'stack': stack, 'grade': grade, 'level': level, 'focus': focus or [], 'experience': experience or [],
         'allow_followup': allow_followup, 'hint_allowed': hint_allowed, 'profile': asdict(profile)},
        Evaluation, 'interview-evaluator', temperature=0, model=os.getenv('INTERVIEW_ASSESSOR_MODEL') or None,
    )
    evidence = _verified_evidence(result.evidence, criteria, history)
    credits = {entry['id']: entry['credit'] for entry in evidence}
    core = [item for item in criteria if not item['bonus']]
    missing = {item['id']: item['weight'] for item in core if credits.get(item['id'], 0) < 1}
    if score_threshold is None:
        score_threshold = profile.advance_when
    decision = result.decision
    if not allow_followup or not missing or _weighted_fraction(core, credits) >= score_threshold:
        decision = 'next'
    if decision == 'hint' and not hint_allowed:
        decision = 'follow_up'
    probe = None
    move = None
    if decision != 'next':
        probe = result.probe_id if result.probe_id in missing else max(missing, key=missing.__getitem__)
        move = 'hint' if decision == 'hint' else (
            result.move if result.move in profile.pressure_moves else profile.pressure_moves[0]
        )
    return {'evidence': evidence, 'feedback': result.feedback, 'next': result.next,
            'decision': decision, 'probe_id': probe, 'move': move}


def _words(text: str) -> list[str]:
    return re.findall(r'\w+', unicodedata.normalize('NFC', text).casefold())


def _reveals_answer(text: str, protected: list[str]) -> bool:
    spoken = ' ' + ' '.join(_words(text)) + ' '
    for secret in protected:
        words = _words(secret)
        if len(words) >= 3 and f" {' '.join(words)} " in spoken:
            return True
        for index in range(len(words) - 7):
            if f" {' '.join(words[index:index + 8])} " in spoken:
                return True
    return False


def _valid_utterance(text: str, decision: str, protected: list[str], dialogue: list[dict]) -> bool:
    if not text or '\n' in text or '**' in text or _reveals_answer(text, protected):
        return False
    questions = [match.end() for match in re.finditer(r'\?(?=\s|$)', text)]
    if decision == 'follow_up' and (questions != [len(text)] or COMPOUND_QUESTION.search(text)):
        return False
    if decision == 'next' and questions or len(questions) > 1:
        return False
    phrase = ' '.join(_words(re.split(r'(?<=[.!])\s+', text)[-1]))
    return bool(phrase) and not any(
        f' {phrase} ' in ' ' + ' '.join(_words(item['text'])) + ' '
        for item in dialogue if item.get('role') == 'interviewer'
    )


def speak(material: dict, criteria: list[dict], assessment: dict, history: list[str], *,
          dialogue: list[dict], stack: str, grade: str, level: str, focus: list[str] | None = None,
          raised_pressure: bool = False) -> str:
    from interview_examples import retrieve_examples

    profile = profile_for(level, raised_pressure=raised_pressure)
    decision = assessment['decision']
    move = assessment.get('move')
    examples = retrieve_examples(stack=stack, topic=material.get('topic') or material.get('title', ''),
                                 move=move, level=level) if move and material.get('technical', True) else []
    target = next((item['text'] for item in criteria if item['id'] == assessment.get('probe_id')), '')
    result = ask_json(
        _with_ios_guidance(INTERVIEWER_PROMPT, material, stack, grade),
        {'material': _material_data(material, include_reference=False), 'history': history, 'dialogue': dialogue,
         'stack': stack, 'grade': grade, 'level': level, 'focus': focus or [], 'profile': asdict(profile),
         'decision': decision, 'move': move, 'target': target, 'examples': examples},
        Utterance, 'interview-speaker', temperature=.7, model=os.getenv('INTERVIEWER_MODEL') or None,
    )
    protected = [str(material.get('reference', '')), *(item['text'] for item in criteria)]
    if _valid_utterance(result.text, decision, protected, dialogue):
        return result.text
    safe = {
        'follow_up': ('Как бы ты проверил своё предположение?', 'Какой конкретный пример это покажет?',
                      'Что случится, если поменять одно условие?'),
        'hint': ('Попробуй разобрать самый простой случай по шагам.',
                 'Подумай, что можно проверить на небольшом примере.'),
        'next': (),
    }
    return next((text for text in safe[decision] if _valid_utterance(text, decision, protected, dialogue)), '')
