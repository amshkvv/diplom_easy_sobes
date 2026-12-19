"""Подробности вакансии, выделенные из исходного текста."""

import sqlalchemy as sa
from alembic import op


revision = '20261209_vacancy_sections'
down_revision = '20261209_vacancy_preparation'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('vacancy_analyses', sa.Column('sections', sa.JSON, nullable=True))


def downgrade():
    op.drop_column('vacancy_analyses', 'sections')
