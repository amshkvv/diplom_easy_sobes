"""Store GitHub account links and a short-lived public repository cache."""

import sqlalchemy as sa
from alembic import op

revision = '20261215_github_identity'
down_revision = '20261211_learning_guide_cache'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'github_identities',
        sa.Column('user_id', sa.String(36), sa.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('github_id', sa.BigInteger(), nullable=False, unique=True),
        sa.Column('login', sa.String(80), nullable=False),
        sa.Column('projects', sa.JSON()),
        sa.Column('refreshed_at', sa.BigInteger()),
    )


def downgrade():
    op.drop_table('github_identities')
