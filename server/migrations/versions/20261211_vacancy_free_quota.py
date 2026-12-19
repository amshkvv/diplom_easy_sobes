"""Добавляет одну бесплатную вакансию на аккаунт в месяц."""

import sqlalchemy as sa
from alembic import op

revision = '20261211_vacancy_free_quota'
down_revision = '20261210_vacancy_company_stack'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('vacancy_analyses') as batch:
        batch.add_column(sa.Column('free_month', sa.String(7), nullable=True))
        batch.create_unique_constraint('uq_vacancy_user_free_month', ['user_id', 'free_month'])


def downgrade():
    with op.batch_alter_table('vacancy_analyses') as batch:
        batch.drop_constraint('uq_vacancy_user_free_month', type_='unique')
        batch.drop_column('free_month')
