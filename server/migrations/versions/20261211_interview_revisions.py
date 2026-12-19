"""История отчётов собеседования и блокировка повторной оценки."""

import sqlalchemy as sa
from alembic import op

revision = '20261211_interview_revisions'
down_revision = '20261211_code_review_attempts'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'interview_report_versions',
        sa.Column('session_id', sa.String(36), sa.ForeignKey('interview_results.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('version', sa.Integer(), primary_key=True),
        sa.Column('request_id', sa.String(36)),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.Column('score', sa.Integer()),
        sa.Column('report', sa.JSON(), nullable=False),
        sa.UniqueConstraint('session_id', 'request_id', name='uq_interview_report_request'),
    )
    op.create_table(
        'interview_reassessment_leases',
        sa.Column('session_id', sa.String(36), sa.ForeignKey('interview_results.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('token', sa.String(36), nullable=False),
        sa.Column('expires_at', sa.BigInteger(), nullable=False),
    )


def downgrade():
    op.drop_table('interview_reassessment_leases')
    op.drop_table('interview_report_versions')
