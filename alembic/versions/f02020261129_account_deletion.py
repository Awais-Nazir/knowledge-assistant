"""Record durable account deletion requests."""

import sqlalchemy as sa

from alembic import op

revision = "f02020261129"
down_revision = "f01920261129"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users", sa.Column("deletion_requested_at", sa.DateTime(timezone=True))
    )
    op.add_column(
        "users",
        sa.Column(
            "clerk_deletion_confirmed",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.create_index(
        "ix_users_pending_deletion",
        "users",
        ["deletion_requested_at"],
        postgresql_where=sa.text("deletion_requested_at IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_users_pending_deletion", table_name="users")
    op.drop_column("users", "clerk_deletion_confirmed")
    op.drop_column("users", "deletion_requested_at")
