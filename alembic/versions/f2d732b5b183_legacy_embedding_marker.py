"""Recognize the historical 384-dimensional embedding revision."""

revision = "f2d732b5b183"
down_revision = "e1febc1b9225"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Fresh installations already use 1536 dimensions. The merge revision
    # reconciles only databases that ran the original 384-dimensional migration.
    pass


def downgrade() -> None:
    pass
