"""Owner-configurable lead fields and question snapshots."""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg
from alembic import op

revision = "f02620261209"
down_revision = "f02520261209"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("bots", sa.Column("lead_form", pg.JSONB(), nullable=False, server_default=sa.text("'{}'")))
    op.add_column("visitor_leads", sa.Column("answers", pg.JSONB(), nullable=False, server_default=sa.text("'[]'")))


def downgrade():
    op.drop_column("visitor_leads", "answers")
    op.drop_column("bots", "lead_form")
