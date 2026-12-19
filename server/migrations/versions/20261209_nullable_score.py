"""Хранение собеседований без выставленного балла."""

import sqlalchemy as sa
from alembic import op


revision = '20261209_nullable_score'
down_revision = '20261209_vacancy_training'
branch_labels = None
depends_on = None


def _update_reports(*, downgrade=False):
    results = sa.table('interview_results', sa.column('id', sa.String(36)), sa.column('score', sa.Integer()),
                       sa.column('report', sa.JSON()))
    connection = op.get_bind()
    where = results.c.score.is_(None) if downgrade else results.c.score == 0
    for row in connection.execute(sa.select(results.c.id, results.c.report).where(where)):
        report = row.report
        if not downgrade:
            questions = report.get('questions')
            all_ungraded = isinstance(questions, list) and bool(questions) and all(
                isinstance(question, dict) and question.get('ungraded') is True for question in questions
            )
            if not all_ungraded and (questions or report.get('headline') != 'Нет заданий с оценкой'):
                continue
        score = 0 if downgrade else None
        updated = {**report, 'score': score, 'blocks': [
            {**block, 'score': score} for block in report.get('blocks', ())
        ]}
        connection.execute(results.update().where(results.c.id == row.id).values(score=score, report=updated))


def upgrade():
    with op.batch_alter_table('interview_results') as batch:
        batch.alter_column('score', existing_type=sa.Integer(), nullable=True)
    _update_reports()


def downgrade():
    _update_reports(downgrade=True)
    with op.batch_alter_table('interview_results') as batch:
        batch.alter_column('score', existing_type=sa.Integer(), nullable=False)
