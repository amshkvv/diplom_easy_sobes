"""Хранит самостоятельные попытки код-ревью."""

import sqlalchemy as sa
from alembic import op

revision = '20261211_code_review_attempts'
down_revision = '20261211_vacancy_free_quota'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'code_review_attempts',
        sa.Column('user_id', sa.String(36), sa.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('stack', sa.String(50), nullable=False),
        sa.Column('slug', sa.String(160), nullable=False),
        sa.Column('text', sa.Text(), nullable=False),
        sa.Column('report', sa.JSON(), nullable=False),
        sa.Column('completed_at', sa.BigInteger(), nullable=False),
    )
    op.create_index('ix_code_review_owner_task', 'code_review_attempts', ['user_id', 'stack', 'slug', 'completed_at'])


def downgrade():
    op.drop_table('code_review_attempts')
