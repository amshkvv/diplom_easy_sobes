"""Редакторские версии материалов и отметки об архивировании."""
import sqlalchemy as sa
from alembic import op

revision = '20261202_catalog'
down_revision = '20261201_resumes'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'catalog_items',
        sa.Column('stack', sa.String(50), primary_key=True),
        sa.Column('kind', sa.String(10), primary_key=True),
        sa.Column('id', sa.String(200), primary_key=True),
        sa.Column('archived', sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column('data', sa.JSON(none_as_null=True), nullable=True),
        sa.CheckConstraint("kind IN ('question', 'livecoding', 'review')", name='ck_catalog_kind'),
        sa.CheckConstraint('archived OR data IS NOT NULL', name='ck_catalog_active_data'),
    )


def downgrade():
    op.drop_table('catalog_items')
