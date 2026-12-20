"""Allow a verified owner to opt into the website's www alias."""

import sqlalchemy as sa

from alembic import op

revision = "f01920261129"
down_revision = "f01820261129"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "bots",
        sa.Column(
            "widget_allow_www", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )


def downgrade() -> None:
    op.drop_column("bots", "widget_allow_www")
