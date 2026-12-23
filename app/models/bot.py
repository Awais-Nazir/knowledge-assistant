import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDMixin


class Bot(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "bots"
    __table_args__ = (
        UniqueConstraint("user_id", "id", name="uq_bots_user_id_id"),
        UniqueConstraint("public_id", name="uq_bots_public_id"),
        UniqueConstraint("hosted_slug", name="uq_bots_hosted_slug"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE")
    )
    public_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), server_default=text("gen_random_uuid()")
    )
    source_draft: Mapped[dict | None] = mapped_column(JSONB)
    source_history: Mapped[list] = mapped_column(JSONB, server_default=text("'[]'"))
    booking_zone: Mapped[str | None] = mapped_column(String(64))
    whatsapp_revision: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    whatsapp_phone_id: Mapped[str | None] = mapped_column(String(32), unique=True)
    hosted_slug: Mapped[str | None] = mapped_column(String(128))
    hosted_session_revision: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True)
    )
    lead_capture_enabled: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false")
    )
    lead_form: Mapped[dict] = mapped_column(JSONB, server_default=text("'{}'"))
    handoff_contacts: Mapped[dict] = mapped_column(JSONB, server_default=text("'{}'"))
    greeting: Mapped[str | None] = mapped_column(Text)
    display_name: Mapped[str | None] = mapped_column(String(100))
    publication_revision: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), server_default=text("gen_random_uuid()")
    )
    colors: Mapped[dict[str, str]] = mapped_column(JSONB, server_default=text("'{}'"))
    fallback_message: Mapped[str | None] = mapped_column(Text)
    allowed_domain: Mapped[str | None] = mapped_column(String(253))
    is_enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    hosted_link_enabled: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false")
    )
    widget_enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    widget_allow_www: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false")
    )
    widget_revision: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), server_default=text("gen_random_uuid()")
    )
    widget_last_seen_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )


class BotSource(Base):
    __tablename__ = "bot_sources"
    __table_args__ = (
        # Both foreign keys include the owner, so a cross-workspace link cannot exist.
        ForeignKeyConstraint(
            ["user_id", "bot_id"],
            ["bots.user_id", "bots.id"],
            name="fk_bot_sources_owned_bot",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["user_id", "document_id"],
            ["documents.user_id", "documents.id"],
            name="fk_bot_sources_owned_document",
            ondelete="CASCADE",
        ),
        Index("ix_bot_sources_user_id_document_id", "user_id", "document_id"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    bot_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    document_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)


class WhatsAppLink(Base, TimestampMixin):
    __tablename__ = "whatsapp_links"

    bot: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bots.public_id", ondelete="CASCADE"), primary_key=True
    )
    phone: Mapped[str] = mapped_column(String(32), unique=True)
    waba: Mapped[str] = mapped_column(String(32), unique=True)
    display: Mapped[str] = mapped_column(Text)
    ciphertext: Mapped[str] = mapped_column(Text)
    coexist: Mapped[bool] = mapped_column(Boolean)
    ready: Mapped[bool] = mapped_column(Boolean, default=False)
    contacts: Mapped[str | None] = mapped_column(Text)
    history: Mapped[str | None] = mapped_column(Text)
    sync_progress: Mapped[int | None]
