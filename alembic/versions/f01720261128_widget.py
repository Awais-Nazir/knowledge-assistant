"""Track website widget sessions and install check-ins."""

import sqlalchemy as sa

from alembic import op

revision = "f01720261128"
down_revision = "f01620261128"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "bots",
        sa.Column(
            "widget_revision",
            sa.Uuid(),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
    )
    op.add_column("bots", sa.Column("widget_last_seen_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("bots", "widget_last_seen_at")
    op.drop_column("bots", "widget_revision")
