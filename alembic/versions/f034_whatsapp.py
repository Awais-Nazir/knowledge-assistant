"""Opt in a published bot to one provisioned WhatsApp number."""

import sqlalchemy as sa

from alembic import op

revision = "f03420261221"
down_revision = "f03320261220"


def channels(values):
    op.drop_constraint("ck_lead_source_channel", "visitor_leads", type_="check")
    op.create_check_constraint(
        "ck_lead_source_channel",
        "visitor_leads",
        f"source_channel IS NULL OR source_channel IN ({values})",
    )


def upgrade():
    op.add_column("bots", sa.Column("whatsapp_revision", sa.UUID()))
    op.add_column("bots", sa.Column("whatsapp_phone_id", sa.String(32)))
    op.create_unique_constraint(
        "uq_bots_whatsapp_phone_id", "bots", ["whatsapp_phone_id"]
    )
    channels("'hosted', 'widget', 'whatsapp'")


def downgrade():
    op.execute(
        "UPDATE visitor_leads SET source_channel=NULL WHERE source_channel='whatsapp'"
    )
    channels("'hosted', 'widget'")
    op.drop_column("bots", "whatsapp_phone_id")
    op.drop_column("bots", "whatsapp_revision")
