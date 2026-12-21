"""Workspace-owned WhatsApp credentials and onboarding checkpoints."""

import sqlalchemy as sa

from alembic import op

revision = "f03520261222"
down_revision = "f03420261221"


def upgrade():
    op.create_table(
        "whatsapp_links",
        sa.Column(
            "bot",
            sa.UUID(),
            sa.ForeignKey("bots.public_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("phone", sa.String(32), unique=True, nullable=False),
        sa.Column("waba", sa.String(32), unique=True, nullable=False),
        sa.Column("display", sa.Text(), nullable=False),
        sa.Column("ciphertext", sa.Text(), nullable=False),
        sa.Column("coexist", sa.Boolean(), nullable=False),
        sa.Column("ready", sa.Boolean(), nullable=False),
        sa.Column("contacts", sa.Text()),
        sa.Column("history", sa.Text()),
        sa.Column("sync_progress", sa.Integer()),
        *[
            sa.Column(
                name,
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            )
            for name in ("created_at", "updated_at")
        ],
    )


def downgrade():
    op.drop_table("whatsapp_links")
