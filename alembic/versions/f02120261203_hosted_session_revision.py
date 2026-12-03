"""Allow hosted sessions to expire independently of the shareable address."""

import sqlalchemy as sa

from alembic import op

revision = "f02120261203"
down_revision = "f02020261129"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("bots", sa.Column("hosted_session_revision", sa.Uuid()))


def downgrade() -> None:
    op.drop_column("bots", "hosted_session_revision")
