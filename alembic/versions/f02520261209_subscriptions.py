"""New-signup trials, question periods and manual payment audit."""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg
from alembic import op

revision = "f02520261209"
down_revision = "f02420261209"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("users", sa.Column("billing_enabled", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_table("subscription_periods",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", pg.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("plan", sa.String(32), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("questions", sa.Integer(), nullable=False),
        sa.Column("used", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("prepaid", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("prepaid_used", sa.Integer(), nullable=False, server_default="0"),
        sa.CheckConstraint("questions > 0 AND used >= 0 AND prepaid >= 0 AND prepaid_used >= 0 AND used <= questions AND prepaid_used <= prepaid", name="ck_period_capacity"),
        sa.CheckConstraint("ends_at > starts_at", name="ck_period_dates"),
    )
    op.create_index("ix_subscription_periods_user_id", "subscription_periods", ["user_id"])
    op.create_index("uq_subscription_trial_user", "subscription_periods", ["user_id"], unique=True, postgresql_where=sa.text("plan = 'trial'"))
    op.create_table("question_reservations",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("period_id", pg.UUID(as_uuid=True), sa.ForeignKey("subscription_periods.id", ondelete="CASCADE"), nullable=False),
        sa.Column("bucket", sa.String(16), nullable=False),
        sa.Column("state", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_question_reservations_period_id", "question_reservations", ["period_id"])
    op.create_table("payment_verifications",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", pg.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("period_id", pg.UUID(as_uuid=True), sa.ForeignKey("subscription_periods.id", ondelete="CASCADE"), nullable=False),
        sa.Column("reference", sa.String(160), nullable=False),
        sa.Column("verified_by", sa.String(120), nullable=False),
        sa.Column("amount_pkr", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("questions", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("reference", name="uq_payment_reference"),
    )


def downgrade():
    op.drop_table("payment_verifications")
    op.drop_table("question_reservations")
    op.drop_table("subscription_periods")
    op.drop_column("users", "billing_enabled")
