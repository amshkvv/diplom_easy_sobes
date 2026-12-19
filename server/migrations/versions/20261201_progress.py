"""История тренировок и полных интервью по аккаунтам."""
from alembic import op
import sqlalchemy as sa

revision = '20261201_progress'
down_revision = '20261201_subscription'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'training_runs',
        sa.Column('user_id', sa.String(36), sa.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('stack', sa.String(50)),
        sa.Column('grade', sa.String(15), nullable=False),
        sa.Column('items', sa.JSON(), nullable=False),
        sa.Column('completed_at', sa.BigInteger(), nullable=False),
    )
    op.create_index('ix_training_user_completed', 'training_runs', ['user_id', 'completed_at'])
    op.create_table(
        'interview_results',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('user_id', sa.String(36), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('stack', sa.String(50), nullable=False),
        sa.Column('grade', sa.String(15), nullable=False),
        sa.Column('score', sa.Integer(), nullable=False),
        sa.Column('report', sa.JSON(), nullable=False),
        sa.Column('completed_at', sa.BigInteger(), nullable=False),
    )
    op.create_index('ix_interview_user_completed', 'interview_results', ['user_id', 'completed_at'])


def downgrade():
    op.drop_table('interview_results')
    op.drop_table('training_runs')
