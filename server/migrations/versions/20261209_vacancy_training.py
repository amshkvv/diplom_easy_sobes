"""Связь завершённых тренировок с темами вакансий."""

import sqlalchemy as sa
from alembic import op


revision = '20261209_vacancy_training'
down_revision = '20261209_vacancy_sections'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('training_runs') as batch:
        batch.add_column(sa.Column('vacancy_id', sa.String(36)))
        batch.add_column(sa.Column('vacancy_topic', sa.String(160)))
        batch.create_foreign_key('fk_training_vacancy', 'vacancy_analyses', ['vacancy_id'], ['id'], ondelete='SET NULL')
        batch.create_index('ix_training_user_vacancy_completed', ['user_id', 'vacancy_id', 'completed_at'])


def downgrade():
    with op.batch_alter_table('training_runs') as batch:
        batch.drop_index('ix_training_user_vacancy_completed')
        batch.drop_constraint('fk_training_vacancy', type_='foreignkey')
        batch.drop_column('vacancy_topic')
        batch.drop_column('vacancy_id')
