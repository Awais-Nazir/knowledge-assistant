"""Preserve the consent window of existing inquiries."""

from alembic import op
import sqlalchemy as sa

revision = "f03220261219"
down_revision = "f03120261213"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "visitor_leads",
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade():
    op.drop_column("visitor_leads", "expires_at")
