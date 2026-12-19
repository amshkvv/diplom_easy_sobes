"""Добавляет направление и работодателя в разбор вакансии."""

import sqlalchemy as sa
from alembic import op

revision = '20261210_vacancy_company_stack'
down_revision = '20261209_vacancy_plan'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('vacancy_analyses', sa.Column('stack', sa.String(50), nullable=False, server_default='ios'))
    op.add_column('vacancy_analyses', sa.Column('employer', sa.String(160), nullable=True))


def downgrade():
    op.drop_column('vacancy_analyses', 'employer')
    op.drop_column('vacancy_analyses', 'stack')
