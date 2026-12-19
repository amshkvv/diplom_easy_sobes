"""Хранит профили навыков по результатам диагностики."""

import sqlalchemy as sa
from alembic import op


revision = '20261211_diagnostic_profile'
down_revision = '20261211_interview_revisions'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'skill_profiles',
        sa.Column('interview_id', sa.String(36), sa.ForeignKey('interview_results.id', ondelete='CASCADE'),
                  primary_key=True),
        sa.Column('user_id', sa.String(36), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('stack', sa.String(50), nullable=False),
        sa.Column('grade', sa.String(15), nullable=False),
        sa.Column('completed_at', sa.BigInteger(), nullable=False),
        sa.Column('topics', sa.JSON(), nullable=False),
    )
    op.create_index('ix_skill_profile_latest', 'skill_profiles', ['user_id', 'stack', 'completed_at', 'interview_id'])


def downgrade():
    op.drop_index('ix_skill_profile_latest', table_name='skill_profiles')
    op.drop_table('skill_profiles')
