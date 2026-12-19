"""Сохраняет план подготовки к вакансии."""

import sqlalchemy as sa
from alembic import op

revision = '20261209_vacancy_plan'
down_revision = '20261209_vacancy_quiz_snapshot'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('vacancy_analyses', sa.Column('preparation_plan', sa.JSON(), nullable=True))


def downgrade():
    op.drop_column('vacancy_analyses', 'preparation_plan')
