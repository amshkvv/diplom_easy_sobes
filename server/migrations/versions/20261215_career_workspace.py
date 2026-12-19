"""Store candidate career sources and vacancy preferences."""

import sqlalchemy as sa
from alembic import op

revision = '20261215_career_workspace'
down_revision = '20261215_github_identity'
branch_labels = None
depends_on = None


def owner(*, primary_key=False):
    return sa.Column('user_id', sa.String(36), sa.ForeignKey('users.id', ondelete='CASCADE'),
                     primary_key=primary_key, nullable=False)


def upgrade():
    op.create_table(
        'career_settings', owner(primary_key=True), sa.Column('stack', sa.String(50)),
        sa.Column('query', sa.String(160), nullable=False), sa.Column('alerts', sa.Boolean(), nullable=False),
        sa.Column('refreshed_at', sa.BigInteger()),
    )
    op.create_table(
        'career_sources', sa.Column('id', sa.String(36), primary_key=True), owner(),
        sa.Column('stack', sa.String(50), nullable=False), sa.Column('kind', sa.String(16), nullable=False),
        sa.Column('title', sa.String(255), nullable=False), sa.Column('data', sa.JSON(), nullable=False),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
    )
    op.create_index('ix_career_source_user_stack', 'career_sources', ['user_id', 'stack', 'created_at'])
    op.create_table(
        'career_recordings',
        sa.Column('source_id', sa.String(36), sa.ForeignKey('career_sources.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('content_type', sa.String(50), nullable=False), sa.Column('content', sa.LargeBinary(), nullable=False),
    )
    op.create_table(
        'career_vacancies', sa.Column('id', sa.String(36), primary_key=True), owner(),
        sa.Column('stack', sa.String(50), nullable=False), sa.Column('external_id', sa.String(32), nullable=False),
        sa.Column('data', sa.JSON(), nullable=False), sa.Column('confidence', sa.Integer()),
        sa.Column('archived', sa.Boolean(), nullable=False), sa.Column('favorite', sa.Boolean(), nullable=False),
        sa.Column('notified', sa.Boolean(), nullable=False), sa.Column('seen', sa.Boolean(), nullable=False),
        sa.Column('updated_at', sa.BigInteger(), nullable=False),
        sa.UniqueConstraint('user_id', 'stack', 'external_id', name='uq_career_vacancy'),
    )
    op.create_index('ix_career_vacancy_user_stack', 'career_vacancies', ['user_id', 'stack'])


def downgrade():
    op.drop_table('career_vacancies')
    op.drop_table('career_recordings')
    op.drop_table('career_sources')
    op.drop_table('career_settings')
