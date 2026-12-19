"""Роли аккаунтов и заявки на публикацию."""
from alembic import op
import sqlalchemy as sa

revision = '20261201_publications'
down_revision = '20261201_initial'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('users') as users:
        users.add_column(sa.Column('role', sa.String(10), server_default='user', nullable=False))
        users.create_check_constraint('ck_user_role', "role IN ('user', 'admin')")

    op.create_table(
        'publications',
        sa.Column('id', sa.String(40), primary_key=True),
        sa.Column('user_id', sa.String(36), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('note_id', sa.String(36), sa.ForeignKey('notes.id', ondelete='SET NULL')),
        sa.Column('title', sa.String(200), nullable=False),
        sa.Column('body', sa.Text(), nullable=False),
        sa.Column('answer', sa.Text(), nullable=False),
        sa.Column('type', sa.String(10), nullable=False),
        sa.Column('topic', sa.String(150), nullable=False),
        sa.Column('stack', sa.String(50), nullable=False),
        sa.Column('grade', sa.String(15), nullable=False),
        sa.Column('company', sa.String(150), nullable=False),
        sa.Column('status', sa.String(10), server_default='pending', nullable=False),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.Column('reviewed_at', sa.BigInteger()),
        sa.Column('reviewer_id', sa.String(36), sa.ForeignKey('users.id', ondelete='SET NULL')),
        sa.CheckConstraint("status IN ('pending', 'approved', 'rejected')", name='ck_publication_status'),
        sa.CheckConstraint("type IN ('question', 'task')", name='ck_publication_type'),
    )
    op.create_index('ix_publications_note_id', 'publications', ['note_id'])
    op.create_index('ix_publications_status_stack', 'publications', ['status', 'stack'])
    op.create_index(
        'uq_pending_publication_note', 'publications', ['note_id'], unique=True,
        postgresql_where=sa.text("status = 'pending'"),
        sqlite_where=sa.text("status = 'pending'"),
    )


def downgrade():
    op.drop_table('publications')
    with op.batch_alter_table('users') as users:
        users.drop_constraint('ck_user_role', type_='check')
        users.drop_column('role')
