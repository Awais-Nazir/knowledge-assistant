"""Store account plan settings and PDF page counts."""

import sqlalchemy as sa

from alembic import op

revision = "f01320261128"
down_revision = "f01220261128"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users", sa.Column("plan", sa.String(32), server_default="free", nullable=False)
    )
    op.add_column("users", sa.Column("plan_expires_at", sa.DateTime(timezone=True)))
    op.add_column(
        "users",
        sa.Column("time_zone", sa.String(64), server_default="UTC", nullable=False),
    )
    op.add_column("documents", sa.Column("page_count", sa.Integer()))


def downgrade() -> None:
    op.drop_column("documents", "page_count")
    op.drop_column("users", "time_zone")
    op.drop_column("users", "plan_expires_at")
    op.drop_column("users", "plan")
