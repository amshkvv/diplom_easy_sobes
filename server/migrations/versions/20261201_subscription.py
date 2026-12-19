"""Срок действия подписки аккаунта."""
from alembic import op
import sqlalchemy as sa

revision = '20261201_subscription'
down_revision = '20261201_publications'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('users', sa.Column('subscription_expires_at', sa.BigInteger(), nullable=True))


def downgrade():
    op.drop_column('users', 'subscription_expires_at')
