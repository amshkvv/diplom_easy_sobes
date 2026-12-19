"""Создаёт демонстрационные аккаунты и отчёт в локальной базе."""
import argparse
import secrets

from sqlalchemy import select
from sqlalchemy.engine import make_url

from accounts import has_active_subscription, hasher
from activity_events import record_activity_event
from database import DATABASE_URL, SessionLocal
from mock_interview_report import build_report
from models import InterviewResult, User, now_ms

PAID_EMAIL = 'paid@easy-sobes.test'
DEMO_PERIOD = 30 * 24 * 60 * 60 * 1000
ACCOUNTS = [
    ('admin@easy-sobes.test', 'Тестовый админ', 'admin', False),
    (PAID_EMAIL, 'Тест с подпиской', 'user', True),
    ('free@easy-sobes.test', 'Тест без подписки', 'user', False),
]
DEMO_REPORT_ID = 'ee727e05-937e-47e1-a107-20f716df3f2a'
DEMO_ANSWERS = [
    {
        'kind': 'theory', 'topic': 'Память', 'question': 'Как в Swift появляется цикл сильных ссылок?',
        'answer': 'Объекты могут удерживать друг друга. Например, объект хранит замыкание, а оно захватывает self. Слабый захват позволяет освободить объект.',
        'score': 100, 'usedHint': False,
        'covered': ['Объяснил цикл сильных ссылок', 'Привёл пример с замыканием и weak self'], 'missing': [],
        'feedback': 'Ответ объясняет причину утечки и показывает, как разорвать цикл.',
        'next': 'Потренируйся находить такие циклы в Memory Graph.',
    },
    {
        'kind': 'theory', 'topic': 'UIKit', 'question': 'Когда обновлять данные экрана во время жизненного цикла UIViewController?',
        'answer': 'Однократную настройку делаю в viewDidLoad, а обновление данных запускаю в viewWillAppear.',
        'score': 50, 'usedHint': False,
        'covered': ['Различил настройку экрана и обновление при показе'],
        'missing': ['Учёл повторные запросы и устаревшие ответы'],
        'feedback': 'Ты выбрал подходящие методы, но не объяснил, что происходит при повторном открытии экрана.',
        'next': 'Объясни, когда брать данные из кеша и как отменять предыдущий запрос.',
    },
    {
        'kind': 'live', 'topic': 'Алгоритмы и структуры данных', 'question': 'Как удалить дубликаты из массива, сохранив порядок элементов?',
        'answer': 'Иду по массиву слева направо. Храню уже встреченные элементы в Set и добавляю в результат только новые. Время в среднем O(n).',
        'score': 75, 'usedHint': True,
        'covered': ['Сохранил порядок первого появления', 'Оценил среднее время работы'],
        'missing': ['Оценил расход дополнительной памяти'],
        'feedback': 'После подсказки подобрал подходящую структуру данных. В ответе не хватает оценки памяти.',
        'next': 'Укажи сложность по памяти через число уникальных элементов.',
    },
    {
        'kind': 'review', 'topic': 'Многопоточность', 'question': 'Что проверить в коде загрузки аватара в ячейке списка?',
        'answer': 'Картинку нужно присваивать на главном потоке, потому что это обновление интерфейса.',
        'score': 50, 'usedHint': False,
        'covered': ['Заметил обновление интерфейса вне главного потока'],
        'missing': ['Учёл переиспользование ячейки и отмену старой загрузки'],
        'feedback': 'Исправление потока полезно, но при прокрутке в ячейке всё ещё может появиться чужой аватар.',
        'next': 'Отменяй запрос при переиспользовании и проверяй идентификатор перед обновлением.',
    },
]


def seed_interview():
    with SessionLocal.begin() as db:
        user = db.scalar(select(User).where(User.email == PAID_EMAIL, User.role == 'user'))
        if user is None:
            raise SystemExit('Сначала создай тестовые аккаунты через npm run server:seed-demo.')
        finished_at = now_ms()
        if not has_active_subscription(user):
            user.subscription_expires_at = finished_at + DEMO_PERIOD
        if db.get(InterviewResult, DEMO_REPORT_ID) is not None:
            print(f'{PAID_EMAIL} | Отчёт iOS уже добавлен.')
            return
        settings = {'grade': 'Middle', 'level': 'standard'}
        report = build_report(settings, DEMO_ANSWERS, finished_at - 14 * 60_000, finished_at)
        report['verdict'] += ' Демонстрационное собеседование.'
        db.add(InterviewResult(
            id=DEMO_REPORT_ID, user_id=user.id, stack='ios', grade=settings['grade'],
            score=report['score'], report=report, completed_at=finished_at,
        ))
        record_activity_event(db, user_id=user.id, kind='interview', source_id=DEMO_REPORT_ID, occurred_at=finished_at)
    print(f'{PAID_EMAIL} | Отчёт iOS добавлен.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--interview', action='store_true', help='Добавить отчёт iOS в аккаунт с подпиской')
    args = parser.parse_args()
    url = make_url(DATABASE_URL)
    if url.get_backend_name() != 'sqlite' and url.host not in {'localhost', '127.0.0.1', '::1'}:
        raise SystemExit('Демонстрационные данные можно создать только в локальной базе.')
    if args.interview:
        seed_interview()
        return

    created = []
    skipped = []
    with SessionLocal.begin() as db:
        emails = [email for email, *_ in ACCOUNTS]
        existing = set(db.scalars(select(User.email).where(User.email.in_(emails))))
        for email, login, role, paid in ACCOUNTS:
            if email in existing:
                skipped.append(email)
                continue
            password = secrets.token_urlsafe(15)
            db.add(User(
                email=email, login=login, role=role, password_hash=hasher.hash(password),
                subscription_expires_at=now_ms() + DEMO_PERIOD if paid else None,
            ))
            created.append((login, email, password))

    for login, email, password in created:
        print(f'{login} | {email} | {password}')
    for email in skipped:
        print(f'{email} — аккаунт уже существует.')


if __name__ == '__main__':
    main()
