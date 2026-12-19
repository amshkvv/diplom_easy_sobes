from typing import Literal

from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, Index, String
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Mapped, Session, mapped_column

from database import Base


ActivityKind = Literal['training', 'interview']


class ActivityEvent(Base):
    __tablename__ = 'activity_events'
    __table_args__ = (
        CheckConstraint("kind IN ('training', 'interview')", name='ck_activity_event_kind'),
        Index('ix_activity_user_occurred', 'user_id', 'occurred_at'),
    )

    user_id: Mapped[str] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    kind: Mapped[ActivityKind] = mapped_column(String(10), primary_key=True)
    source_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    occurred_at: Mapped[int] = mapped_column(BigInteger)


def record_activity_event(
    db: Session, *, user_id: str, kind: ActivityKind, source_id: str, occurred_at: int,
) -> None:
    """Записывает событие завершения в текущей транзакции. При повторе сохраняет исходное время."""
    insert = sqlite.insert if db.get_bind().dialect.name == 'sqlite' else postgresql.insert
    statement = insert(ActivityEvent).values(
        user_id=user_id, kind=kind, source_id=source_id, occurred_at=occurred_at,
    )
    db.execute(statement.on_conflict_do_nothing(index_elements=['user_id', 'kind', 'source_id']))
