"""Назначение администратора существующему аккаунту оператором базы."""
import argparse

from sqlalchemy import update

from database import SessionLocal
from models import User


def main():
    parser = argparse.ArgumentParser(description='Назначить администратора по почте аккаунта')
    parser.add_argument('email')
    args = parser.parse_args()
    with SessionLocal.begin() as db:
        user_id = db.scalar(
            update(User).where(User.email == args.email.strip().lower())
            .values(role='admin').returning(User.id)
        )
        if user_id is None:
            parser.exit(1, 'Аккаунт с такой почтой не найден.\n')
    print('Роль администратора назначена.')


if __name__ == '__main__':
    main()
