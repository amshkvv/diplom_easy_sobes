"""Сохранённые разборы вакансий и статусы требований."""

import sqlalchemy as sa
from alembic import op


revision = '20261209_vacancy_preparation'
down_revision = '20261207_interview_rubrics'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'vacancy_analyses',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('user_id', sa.String(36), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('resume_id', sa.String(36), sa.ForeignKey('resume_records.id', ondelete='SET NULL')),
        sa.Column('title', sa.String(160), nullable=False),
        sa.Column('text', sa.Text, nullable=False),
        sa.Column('grade', sa.String(15), nullable=False),
        sa.Column('requirements', sa.JSON, nullable=False),
        sa.Column('statuses', sa.JSON, nullable=False),
        sa.Column('created_at', sa.BigInteger, nullable=False),
    )
    op.create_index('ix_vacancy_user_created', 'vacancy_analyses', ['user_id', 'created_at'])
    op.create_index('ix_vacancy_analyses_resume_id', 'vacancy_analyses', ['resume_id'])


def downgrade():
    op.drop_table('vacancy_analyses')
