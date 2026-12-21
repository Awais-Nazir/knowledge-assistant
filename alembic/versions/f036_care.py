"""Appointment preferences and booking-scoped delivery state."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "f03620261223"
down_revision = "f03520261222"
columns = (("bots", "automation"), ("appointments", "care"))


def upgrade():
    for table, name in columns:
        op.add_column(
            table, sa.Column(name, JSONB(), nullable=False, server_default="{}")
        )


def downgrade():
    for table, name in reversed(columns):
        op.drop_column(table, name)
