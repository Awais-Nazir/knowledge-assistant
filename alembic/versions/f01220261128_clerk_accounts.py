"""Allow Clerk-managed accounts without a local password."""

import sqlalchemy as sa

from alembic import op

revision = "f01220261128"
down_revision = "f01120261128"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "users", "hashed_password", existing_type=sa.String(255), nullable=True
    )


def downgrade() -> None:
    # PostgreSQL rejects this downgrade if any Clerk-only accounts exist.
    op.alter_column(
        "users", "hashed_password", existing_type=sa.String(255), nullable=False
    )
