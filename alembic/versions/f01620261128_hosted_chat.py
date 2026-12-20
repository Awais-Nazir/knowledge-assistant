"""Add public bot controls and expiring visitor questions."""

import sqlalchemy as sa

from alembic import op

revision = "f01620261128"
down_revision = "f01520261128"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("bots", sa.Column("display_name", sa.String(100), nullable=True))
    op.add_column(
        "bots",
        sa.Column(
            "publication_revision",
            sa.Uuid(),
            nullable=False,
            server_default=sa.text("gen_random_uuid()"),
        ),
    )
    op.create_table(
        "visitor_questions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "bot_id",
            sa.Uuid(),
            sa.ForeignKey("bots.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("answered", sa.Boolean(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index(
        "ix_visitor_questions_bot_created",
        "visitor_questions",
        ["bot_id", "created_at"],
    )
    op.create_index(
        "ix_visitor_questions_created_at", "visitor_questions", ["created_at"]
    )
    op.create_table(
        "public_bot_control",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("paused", sa.Boolean(), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_public_bot_control_singleton"),
    )
    op.execute("INSERT INTO public_bot_control (id, paused) VALUES (1, false)")
    op.create_table(
        "public_bot_audit",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "actor_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")
        ),
        sa.Column("paused", sa.Boolean(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_table("public_bot_audit")
    op.drop_table("public_bot_control")
    op.drop_table("visitor_questions")
    op.drop_column("bots", "publication_revision")
    op.drop_column("bots", "display_name")
