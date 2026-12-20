"""Bounded OCR and imported page provenance."""

import sqlalchemy as sa
from alembic import op

revision = "f02320261209"
down_revision = "f02220261209"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("documents", sa.Column("source_url", sa.String(2048)))
    op.add_column(
        "documents",
        sa.Column(
            "ocr_requested", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )


def downgrade():
    op.drop_column("documents", "ocr_requested")
    op.drop_column("documents", "source_url")
