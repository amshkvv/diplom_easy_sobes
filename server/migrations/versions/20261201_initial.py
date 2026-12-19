"""Учётные записи и заметки."""
from alembic import op
import sqlalchemy as sa

revision = '20261201_initial'
down_revision = None
branch_labels = None
depends_on = None

def upgrade():
    op.create_table('users', sa.Column('id', sa.String(36), primary_key=True), sa.Column('email', sa.String(254), nullable=False), sa.Column('login', sa.String(80), nullable=False), sa.Column('password_hash', sa.Text(), nullable=False), sa.Column('created_at', sa.BigInteger(), nullable=False))
    op.create_index('ix_users_email', 'users', ['email'], unique=True)
    op.create_table('user_sessions', sa.Column('token_hash', sa.String(64), primary_key=True), sa.Column('user_id', sa.String(36), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False), sa.Column('expires_at', sa.BigInteger(), nullable=False))
    op.create_index('ix_user_sessions_user_id', 'user_sessions', ['user_id'])
    op.create_table('note_folders', sa.Column('id', sa.String(36), primary_key=True), sa.Column('user_id', sa.String(36), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False), sa.Column('name', sa.String(150), nullable=False), sa.Column('source_id', sa.String(100)), sa.Column('created_at', sa.BigInteger(), nullable=False), sa.UniqueConstraint('user_id', 'source_id', name='uq_folder_source'))
    op.create_index('ix_note_folders_user_id', 'note_folders', ['user_id'])
    op.create_table('notes', sa.Column('id', sa.String(36), primary_key=True), sa.Column('user_id', sa.String(36), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False), sa.Column('folder_id', sa.String(36), sa.ForeignKey('note_folders.id', ondelete='CASCADE'), nullable=False), sa.Column('title', sa.String(200), nullable=False), sa.Column('source_id', sa.String(100)), sa.Column('text', sa.Text(), nullable=False), sa.Column('created_at', sa.BigInteger(), nullable=False), sa.Column('updated_at', sa.BigInteger(), nullable=False), sa.UniqueConstraint('user_id', 'source_id', name='uq_note_source'))
    op.create_index('ix_notes_user_id', 'notes', ['user_id'])
    op.create_index('ix_notes_folder_id', 'notes', ['folder_id'])

def downgrade():
    op.drop_table('notes')
    op.drop_table('note_folders')
    op.drop_table('user_sessions')
    op.drop_table('users')
