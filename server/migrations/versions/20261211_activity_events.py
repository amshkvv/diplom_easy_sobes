"""События завершения тренировок и мок-интервью."""

import sqlalchemy as sa
from alembic import op


revision = '20261211_activity_events'
down_revision = '20261211_diagnostic_profile'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'activity_events',
        sa.Column('user_id', sa.String(36), sa.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('kind', sa.String(10), primary_key=True),
        sa.Column('source_id', sa.String(36), primary_key=True),
        sa.Column('occurred_at', sa.BigInteger(), nullable=False),
        sa.CheckConstraint("kind IN ('training', 'interview')", name='ck_activity_event_kind'),
    )
    op.create_index('ix_activity_user_occurred', 'activity_events', ['user_id', 'occurred_at'])
    op.execute("""
        INSERT INTO activity_events (user_id, kind, source_id, occurred_at)
        SELECT user_id, 'training', id, completed_at
        FROM training_runs
    """)
    op.execute("""
        INSERT INTO activity_events (user_id, kind, source_id, occurred_at)
        SELECT result.user_id, 'interview', result.id, result.completed_at
        FROM interview_results AS result
        JOIN interview_sessions AS live_session
          ON live_session.id = result.id AND live_session.user_id = result.user_id
        WHERE live_session.status = 'completed'
    """)


def downgrade():
    op.drop_table('activity_events')
