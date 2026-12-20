"""Offer individual 30-minute appointments."""

import sqlalchemy as sa

from alembic import op

revision = "f03320261220"
down_revision = "f03220261219"


def upgrade():
    op.create_table(
        "appointments",
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column(
            "bot_id",
            sa.UUID(),
            sa.ForeignKey("bots.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("name", sa.String()),
        sa.Column("email", sa.String()),
        sa.Column("topic", sa.String()),
        sa.Column("channel", sa.String()),
        sa.Column("session_key", sa.String(), unique=True),
        sa.Column("contacted", sa.Boolean(), nullable=False),
    )
    op.create_index(
        "ix_appointments_bot_start",
        "appointments",
        ["bot_id", "starts_at"],
        unique=True,
    )


def downgrade():
    op.drop_table("appointments")
