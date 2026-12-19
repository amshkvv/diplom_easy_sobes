"""Выданные вопросы целевых тренировок до сохранения попытки."""

import sqlalchemy as sa
from alembic import op


revision = '20261209_vacancy_quiz_snapshot'
down_revision = '20261209_nullable_score'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'vacancy_quiz_snapshots',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('user_id', sa.String(36), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('vacancy_id', sa.String(36), sa.ForeignKey('vacancy_analyses.id', ondelete='CASCADE'), nullable=False),
        sa.Column('topic', sa.String(160), nullable=False),
        sa.Column('grade', sa.String(15), nullable=False),
        sa.Column('cards', sa.JSON(), nullable=False),
    )


def downgrade():
    op.drop_table('vacancy_quiz_snapshots')
