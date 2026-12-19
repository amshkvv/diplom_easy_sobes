"""One outstanding recovery token per user."""
import sqlalchemy as sa
from alembic import op

revision = '20261217_password_reset'
down_revision = '20261215_career_workspace'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('password_resets',
                    sa.Column('user_id', sa.String(36), sa.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True),
                    sa.Column('token_hash', sa.String(64), nullable=False, unique=True),
                    sa.Column('issued_at', sa.BigInteger(), nullable=False))


def downgrade():
    op.drop_table('password_resets')
