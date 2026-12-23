"""Private source drafts, publication history and owner follow-up."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "f03620261223"
down_revision = "f03520261222"


def upgrade():
    op.add_column("bots", sa.Column("source_draft", JSONB))
    op.add_column(
        "bots", sa.Column("source_history", JSONB, nullable=False, server_default="[]")
    )
    op.add_column("bots", sa.Column("booking_zone", sa.String(64)))
    op.add_column("visitor_leads", sa.Column("followup_stage", sa.String(16)))
    op.add_column("visitor_leads", sa.Column("owner_note", sa.String(1000)))
    op.add_column("visitor_leads", sa.Column("remind_at", sa.DateTime(timezone=True)))
    op.add_column("appointments", sa.Column("outcome", sa.String(16)))
    op.add_column("appointments", sa.Column("owner_note", sa.String(1000)))


def downgrade():
    for table, names in [
        ("appointments", ["owner_note", "outcome"]),
        ("visitor_leads", ["remind_at", "owner_note", "followup_stage"]),
        ("bots", ["booking_zone", "source_history", "source_draft"]),
    ]:
        for name in names:
            op.drop_column(table, name)
