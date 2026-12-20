"""Index bounded sparse retrieval for growing document collections."""
from alembic import op

revision = "f01020261114"
down_revision = "e1febc1b9225"
branch_labels = None
depends_on = None


def upgrade():
    with op.get_context().autocommit_block():
        op.execute("CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_document_chunks_search ON document_chunks USING gin (to_tsvector('simple', content))")


def downgrade():
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_document_chunks_search")
