"""Add Clerk account identifiers and workspace-owned bots and sources."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "f01120261128"
down_revision = "f01020261114"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("clerk_user_id", sa.String(255), nullable=True))
    op.create_unique_constraint("uq_users_clerk_user_id", "users", ["clerk_user_id"])
    op.create_unique_constraint(
        "uq_documents_user_id_id", "documents", ["user_id", "id"]
    )

    op.create_table(
        "bots",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column(
            "public_id",
            sa.Uuid(),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("hosted_slug", sa.String(128), nullable=True),
        sa.Column("greeting", sa.Text(), nullable=True),
        sa.Column(
            "colors", postgresql.JSONB(), server_default=sa.text("'{}'"), nullable=False
        ),
        sa.Column("fallback_message", sa.Text(), nullable=True),
        sa.Column("allowed_domain", sa.String(253), nullable=True),
        sa.Column(
            "is_enabled", sa.Boolean(), server_default=sa.false(), nullable=False
        ),
        sa.Column(
            "hosted_link_enabled",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column(
            "widget_enabled", sa.Boolean(), server_default=sa.false(), nullable=False
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("user_id", "id", name="uq_bots_user_id_id"),
        sa.UniqueConstraint("public_id", name="uq_bots_public_id"),
        sa.UniqueConstraint("hosted_slug", name="uq_bots_hosted_slug"),
    )
    op.create_table(
        "bot_sources",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("bot_id", sa.Uuid(), primary_key=True),
        sa.Column("document_id", sa.Uuid(), primary_key=True),
        sa.ForeignKeyConstraint(
            ["user_id", "bot_id"],
            ["bots.user_id", "bots.id"],
            name="fk_bot_sources_owned_bot",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "document_id"],
            ["documents.user_id", "documents.id"],
            name="fk_bot_sources_owned_document",
            ondelete="CASCADE",
        ),
    )
    op.create_index(
        "ix_bot_sources_user_id_document_id", "bot_sources", ["user_id", "document_id"]
    )
    op.execute("INSERT INTO bots (id, user_id) SELECT gen_random_uuid(), id FROM users")


def downgrade() -> None:
    op.drop_table("bot_sources")
    op.drop_table("bots")
    op.drop_constraint("uq_documents_user_id_id", "documents", type_="unique")
    op.drop_constraint("uq_users_clerk_user_id", "users", type_="unique")
    op.drop_column("users", "clerk_user_id")
