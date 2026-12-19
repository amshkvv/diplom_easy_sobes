"""One-time password recovery for accounts with an email address."""
import logging
import os
import secrets
import smtplib
import ssl
from email.message import EmailMessage
from urllib.parse import urlsplit

from fastapi import APIRouter, BackgroundTasks, HTTPException
from pydantic import Field
from sqlalchemy import BigInteger, ForeignKey, String, delete, select
from sqlalchemy.orm import Mapped, mapped_column

from accounts import Db, EmailInput, GITHUB_EMAIL_SUFFIX, PasswordInput, digest, hasher
from database import Base
from models import User, UserSession, now_ms

router = APIRouter(prefix='/api/auth/password')
log = logging.getLogger(__name__)
LIFETIME = 30 * 60_000
COOLDOWN = 2 * 60_000


class PasswordReset(Base):
    __tablename__ = 'password_resets'
    user_id: Mapped[str] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    issued_at: Mapped[int] = mapped_column(BigInteger)


class Replacement(PasswordInput):
    token: str = Field(min_length=30, max_length=128)


def mail_origin() -> str:
    origin = os.getenv('PASSWORD_RESET_ORIGIN', '').rstrip('/')
    parsed = urlsplit(origin)
    if parsed.scheme != 'https' or not parsed.hostname or parsed.path or parsed.username or parsed.password or parsed.query or parsed.fragment:
        return ''
    required = ('SMTP_HOST', 'SMTP_USER', 'SMTP_PASSWORD', 'SMTP_FROM')
    return origin if all(os.getenv(key) for key in required) else ''


def send_reset(address: str, link: str):
    message = EmailMessage()
    message['From'] = os.environ['SMTP_FROM']
    message['To'] = address
    message['Subject'] = 'Восстановление пароля easy-sobes'
    message.set_content(f'Чтобы задать новый пароль, открой ссылку в течение 30 минут.\n\n{link}\n\n'
                        'Если ты не запрашивал восстановление, просто пропусти это письмо.')
    try:
        with smtplib.SMTP_SSL(os.environ['SMTP_HOST'], int(os.getenv('SMTP_PORT', '465')),
                              timeout=15, context=ssl.create_default_context()) as client:
            client.login(os.environ['SMTP_USER'], os.environ['SMTP_PASSWORD'])
            client.send_message(message)
    except (OSError, smtplib.SMTPException):
        log.error('Сбой SMTP при доставке письма восстановления')


@router.post('/request', status_code=202)
def request_reset(data: EmailInput, tasks: BackgroundTasks, db: Db):
    origin = mail_origin()
    if not origin:
        raise HTTPException(503, 'Отправка писем восстановления пока недоступна.')
    user = db.scalar(select(User).where(User.email == data.email).with_for_update())
    if user and not user.email.endswith(GITHUB_EMAIL_SUFFIX):
        stamp = now_ms()
        row = db.get(PasswordReset, user.id)
        if row is None or row.issued_at <= stamp - COOLDOWN:
            token = secrets.token_urlsafe(32)
            if row is None:
                row = PasswordReset(user_id=user.id)
                db.add(row)
            row.token_hash = digest(token)
            row.issued_at = stamp
            db.commit()
            tasks.add_task(send_reset, user.email, f'{origin}/auth?reset=1#token={token}')
    return {'accepted': True}


@router.post('/reset', status_code=204)
def reset_password(data: Replacement, db: Db):
    token_hash = digest(data.token)
    valid = (PasswordReset.token_hash == token_hash, PasswordReset.issued_at > now_ms() - LIFETIME)
    owner = db.scalar(select(PasswordReset.user_id).where(*valid))
    user = db.scalar(select(User).where(User.id == owner).with_for_update()) if owner else None
    if not user or not db.execute(delete(PasswordReset).where(PasswordReset.user_id == user.id, *valid)).rowcount:
        raise HTTPException(400, 'Ссылка истекла или уже использована. Запроси новое письмо.')
    user.password_hash = hasher.hash(data.password)
    db.execute(delete(UserSession).where(UserSession.user_id == user.id))
    db.commit()
