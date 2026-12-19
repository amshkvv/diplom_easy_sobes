"""Личные резюме и история проверок ATS."""
import sqlalchemy as sa
from alembic import op

revision = '20261201_resumes'
down_revision = '20261201_avatar'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'resume_records',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('user_id', sa.String(36), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('legacy_id', sa.String(100)),
        sa.Column('data', sa.JSON(), nullable=False),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.UniqueConstraint('user_id', 'legacy_id', name='uq_resume_user_legacy'),
    )
    op.create_index('ix_resume_user_created', 'resume_records', ['user_id', 'created_at'])
    op.create_table(
        'resume_assessments',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('user_id', sa.String(36), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('resume_id', sa.String(36), sa.ForeignKey('resume_records.id', ondelete='SET NULL')),
        sa.Column('snapshot', sa.JSON()),
        sa.Column('checked_at', sa.BigInteger(), nullable=False),
    )
    op.create_index('ix_resume_assessment_date', 'resume_assessments', ['resume_id', 'checked_at'])
    op.create_index('ix_resume_quota_date', 'resume_assessments', ['user_id', 'checked_at'])


def downgrade():
    op.drop_table('resume_assessments')
    op.drop_table('resume_records')
