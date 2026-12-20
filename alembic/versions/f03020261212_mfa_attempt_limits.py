"""Persist account-wide MFA attempt limits and lockout.

Revision ID: f03020261212
Revises: f02920261212
"""

import sqlalchemy as sa

from alembic import op

revision = "f03020261212"
down_revision = "f02920261212"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "user_mfa",
        sa.Column("failed_attempts", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "user_mfa", sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True)
    )
    op.create_check_constraint(
        "ck_user_mfa_attempts", "user_mfa", "failed_attempts >= 0"
    )


def downgrade():
    op.drop_constraint("ck_user_mfa_attempts", "user_mfa", type_="check")
    op.drop_column("user_mfa", "locked_until")
    op.drop_column("user_mfa", "failed_attempts")
