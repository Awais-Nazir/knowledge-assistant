"""Store visitor answer attribution and initialize workspace time zones once."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "f01820261129"
down_revision = "f01720261128"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "visitor_questions",
        sa.Column("source_document_ids", postgresql.ARRAY(postgresql.UUID())),
    )
    op.add_column(
        "users",
        sa.Column(
            "time_zone_detected",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.execute("UPDATE users SET time_zone_detected = true WHERE time_zone <> 'UTC'")


def downgrade():
    op.drop_column("users", "time_zone_detected")
    op.drop_column("visitor_questions", "source_document_ids")
