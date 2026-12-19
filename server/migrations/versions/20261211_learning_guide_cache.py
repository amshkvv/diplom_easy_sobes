"""Добавляет общий кэш учебных разборов по известным навыкам."""

import sqlalchemy as sa
from alembic import op

revision = '20261211_learning_guide_cache'
down_revision = '20261211_activity_events'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'reusable_study_guides',
        sa.Column('version', sa.String(12), primary_key=True),
        sa.Column('stack', sa.String(50), primary_key=True),
        sa.Column('grade', sa.String(15), primary_key=True),
        sa.Column('term', sa.String(160), primary_key=True),
        sa.Column('guide', sa.JSON(), nullable=False),
    )


def downgrade():
    op.drop_table('reusable_study_guides')
