"""Owner-only Library categories."""

import sqlalchemy as sa

from alembic import op

revision = "f03720261224"
down_revision = "f03620261223"


def upgrade():
    op.add_column("documents", sa.Column("category", sa.String(60)))


def downgrade():
    op.drop_column("documents", "category")
