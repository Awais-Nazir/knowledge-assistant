"""Allow an owner to reopen a cancelled appointment time."""

import sqlalchemy as sa

from alembic import op

revision = "f03820261225"
down_revision = "f03720261224"
INDEX = "ix_appointments_bot_start"


def upgrade():
    op.add_column("appointments", sa.Column("cancellation_reason", sa.String(1000)))
    op.drop_index(INDEX, table_name="appointments")
    op.create_index(
        INDEX,
        "appointments",
        ["bot_id", "starts_at"],
        unique=True,
        postgresql_where=sa.text("outcome IS DISTINCT FROM 'cancelled'"),
    )
    op.execute("UPDATE appointments SET session_key = NULL WHERE outcome = 'cancelled'")


def downgrade():
    # The old uniqueness constraint must succeed before removing any history.
    op.drop_index(INDEX, table_name="appointments")
    op.create_index(INDEX, "appointments", ["bot_id", "starts_at"], unique=True)
    op.drop_column("appointments", "cancellation_reason")
