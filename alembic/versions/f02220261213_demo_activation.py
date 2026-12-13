"""Persist demo workspace activation independently from paid entitlements."""

import sqlalchemy as sa

from alembic import op

revision = "f02220261213"
down_revision = "f02120261203"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "activation_status",
            sa.String(32),
            server_default="not_required",
            nullable=False,
        ),
    )
    op.add_column("users", sa.Column("activation_plan", sa.String(32)))
    for name in ("activation_requested_at", "activated_at", "activation_email_sent_at"):
        op.add_column("users", sa.Column(name, sa.DateTime(timezone=True)))


def downgrade() -> None:
    for name in (
        "activation_email_sent_at",
        "activated_at",
        "activation_requested_at",
        "activation_plan",
        "activation_status",
    ):
        op.drop_column("users", name)
