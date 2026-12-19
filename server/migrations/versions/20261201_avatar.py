"""Хранение аватаров пользователей."""
from alembic import op
import sqlalchemy as sa

revision = '20261201_avatar'
down_revision = '20261201_progress'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('users', sa.Column('avatar_revision', sa.String(32)))
    op.add_column('users', sa.Column('avatar_data', sa.LargeBinary()))


def downgrade():
    op.drop_column('users', 'avatar_data')
    op.drop_column('users', 'avatar_revision')
