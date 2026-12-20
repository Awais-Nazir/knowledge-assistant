"""Validated inquiry channel snapshots; historical origins remain unknown."""

import sqlalchemy as sa
from alembic import op

revision = "f02720261210"
down_revision = "f02620261209"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "visitor_leads", sa.Column("source_channel", sa.String(16), nullable=True)
    )
    op.add_column(
        "visitor_leads", sa.Column("source_origin", sa.String(2048), nullable=True)
    )
    op.create_check_constraint(
        "ck_lead_source_channel",
        "visitor_leads",
        "source_channel IS NULL OR source_channel IN ('hosted', 'widget')",
    )


def downgrade():
    op.drop_constraint("ck_lead_source_channel", "visitor_leads", type_="check")
    op.drop_column("visitor_leads", "source_origin")
    op.drop_column("visitor_leads", "source_channel")
