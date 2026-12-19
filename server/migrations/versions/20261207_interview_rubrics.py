"""Мастер-рубрики и результаты пакетного аудита."""

import sqlalchemy as sa
from alembic import op


revision = '20261207_interview_rubrics'
down_revision = '20261202_mock_interview'
branch_labels = None
depends_on = None


def _identity_columns():
    return [
        sa.Column('stack', sa.String(50), primary_key=True),
        sa.Column('kind', sa.String(10), primary_key=True),
        sa.Column('material_id', sa.String(200), primary_key=True),
        sa.Column('source_hash', sa.String(64), primary_key=True),
        sa.Column('version', sa.Integer, primary_key=True),
    ]


def upgrade():
    op.create_table(
        'interview_rubrics',
        *_identity_columns(),
        sa.Column('source', sa.JSON, nullable=False),
        sa.Column('items', sa.JSON, nullable=False),
        sa.Column('created_at', sa.BigInteger, nullable=False),
        sa.Column('human_review', sa.JSON(none_as_null=True)),
    )
    op.create_table(
        'interview_rubric_audits',
        *_identity_columns(),
        sa.Column('auditor_model', sa.String(200), primary_key=True),
        sa.Column('audit', sa.JSON(none_as_null=True)),
        sa.Column('failure', sa.JSON(none_as_null=True)),
        sa.CheckConstraint('(audit IS NULL) <> (failure IS NULL)', name='ck_interview_rubric_audit_outcome'),
    )


def downgrade():
    op.drop_table('interview_rubric_audits')
    op.drop_table('interview_rubrics')
