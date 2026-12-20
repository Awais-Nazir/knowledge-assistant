"""Business profiles and owner-authored knowledge sources."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "f02220261209"
down_revision = "f02120261203"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "business_profiles",
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("industry", sa.String(32), nullable=False),
        sa.Column("contact_email", sa.String(255)),
        sa.Column("phone", sa.String(32)),
        sa.Column("whatsapp", sa.String(32)),
        sa.Column("website", sa.String(500)),
        sa.Column("languages", postgresql.JSONB(), nullable=False),
        sa.Column("tested_revision", postgresql.UUID(as_uuid=True)),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
    )
    op.add_column(
        "documents",
        sa.Column("source_kind", sa.String(16), nullable=False, server_default="file"),
    )
    op.add_column("documents", sa.Column("question", sa.Text()))
    op.add_column("documents", sa.Column("answer", sa.Text()))


def downgrade():
    op.drop_column("documents", "answer")
    op.drop_column("documents", "question")
    op.drop_column("documents", "source_kind")
    op.drop_table("business_profiles")
