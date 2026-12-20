"""Merge the legacy branch and retain its original vectors."""

import sqlalchemy as sa
from pgvector.sqlalchemy import Vector

from alembic import op

revision = "f01520261128"
down_revision = ("f01420261128", "f2d732b5b183")
branch_labels = None
depends_on = None


def upgrade() -> None:
    dimension = op.get_bind().scalar(
        sa.text("""
            SELECT pg_catalog.format_type(atttypid, atttypmod)
            FROM pg_attribute
            WHERE attrelid = 'document_chunks'::regclass AND attname = 'embedding'
        """)
    )
    if dimension not in {"vector(384)", "vector(1536)"}:
        raise RuntimeError(f"Unexpected existing Folio embedding type: {dimension}")

    op.create_table(
        "legacy_chunk_embeddings",
        sa.Column("chunk_id", sa.Uuid(), primary_key=True),
        sa.Column("embedding", Vector(384), nullable=False),
        sa.ForeignKeyConstraint(
            ["chunk_id"], ["document_chunks.id"], ondelete="CASCADE"
        ),
    )
    if dimension == "vector(384)":
        op.execute("""
            INSERT INTO legacy_chunk_embeddings (chunk_id, embedding)
            SELECT id, embedding FROM document_chunks WHERE embedding IS NOT NULL
        """)
        op.execute(
            "UPDATE document_chunks SET embedding = NULL WHERE embedding IS NOT NULL"
        )
        op.alter_column(
            "document_chunks",
            "embedding",
            existing_type=Vector(384),
            type_=Vector(1536),
            existing_nullable=True,
        )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS (SELECT 1 FROM legacy_chunk_embeddings)")
    ):
        raise RuntimeError("Retained legacy vectors prevent a lossy downgrade.")
    op.drop_table("legacy_chunk_embeddings")
