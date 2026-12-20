"""Optional business description; existing profiles remain valid."""

import sqlalchemy as sa

from alembic import op

revision = "f02820261211"
down_revision = "f02720261210"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "business_profiles", sa.Column("description", sa.Text(), nullable=True)
    )


def downgrade():
    op.drop_column("business_profiles", "description")
