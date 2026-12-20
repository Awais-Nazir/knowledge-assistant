"""Consented callback requests, inquiry follow-up and answer feedback."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from alembic import op

revision = "f02420261209"
down_revision = "f02320261209"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "bots",
        sa.Column(
            "lead_capture_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column(
        "bots",
        sa.Column(
            "handoff_contacts", postgresql.JSONB(), nullable=False, server_default="{}"
        ),
    )
    op.add_column(
        "visitor_questions",
        sa.Column(
            "needs_follow_up", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )
    op.add_column("visitor_questions", sa.Column("session_hash", sa.String(64)))
    op.add_column("visitor_questions", sa.Column("feedback_helpful", sa.Boolean()))
    op.create_table(
        "visitor_leads",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "bot_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("bots.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("session_hash", sa.String(64), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("email", sa.String(255)),
        sa.Column("phone", sa.String(32)),
        sa.Column("message", sa.String(500)),
        sa.Column(
            "needs_follow_up", sa.Boolean(), nullable=False, server_default=sa.true()
        ),
        sa.Column("consented_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("bot_id", "session_hash", name="uq_lead_bot_session"),
    )
    op.create_index("ix_leads_bot_created", "visitor_leads", ["bot_id", "created_at"])


def downgrade():
    op.drop_table("visitor_leads")
    for column in ("feedback_helpful", "session_hash", "needs_follow_up"):
        op.drop_column("visitor_questions", column)
    op.drop_column("bots", "handoff_contacts")
    op.drop_column("bots", "lead_capture_enabled")
