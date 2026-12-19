"""Сохраняемые сессии полного мок-интервью."""
import sqlalchemy as sa
from alembic import op


revision = '20261202_mock_interview'
down_revision = '20261202_catalog'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'interview_sessions',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('user_id', sa.String(36), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('status', sa.String(10), nullable=False),
        sa.Column('settings', sa.JSON, nullable=False),
        sa.Column('materials', sa.JSON, nullable=False),
        sa.Column('messages', sa.JSON, nullable=False),
        sa.Column('answers', sa.JSON, nullable=False),
        sa.Column('checklist', sa.JSON, nullable=False),
        sa.Column('processed', sa.JSON, nullable=False),
        sa.Column('cursor', sa.Integer, nullable=False),
        sa.Column('revision', sa.Integer, nullable=False),
        sa.Column('deadline_at', sa.BigInteger),
        sa.Column('started_at', sa.BigInteger, nullable=False),
        sa.CheckConstraint("status IN ('active', 'completed', 'abandoned')", name='ck_interview_session_status'),
    )
    op.create_index('ix_interview_sessions_user_id', 'interview_sessions', ['user_id'])
    active = sa.text("status = 'active'")
    op.create_index('uq_active_interview_user', 'interview_sessions', ['user_id'], unique=True,
                    postgresql_where=active, sqlite_where=active)


def downgrade():
    op.drop_table('interview_sessions')
