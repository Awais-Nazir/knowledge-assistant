import uuid
from datetime import datetime, timedelta

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, UUIDMixin


class VisitorQuestion(UUIDMixin, Base):
    __tablename__ = "visitor_questions"
    __table_args__ = (
        Index("ix_visitor_questions_bot_created", "bot_id", "created_at"),
        Index("ix_visitor_questions_created_at", "created_at"),
    )

    bot_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("bots.id", ondelete="CASCADE"))
    question: Mapped[str] = mapped_column(Text)
    answered: Mapped[bool]
    needs_follow_up: Mapped[bool] = mapped_column(Boolean, server_default="false")
    session_hash: Mapped[str | None] = mapped_column(String(64))
    feedback_helpful: Mapped[bool | None] = mapped_column(Boolean)
    source_document_ids: Mapped[list[uuid.UUID] | None] = mapped_column(ARRAY(UUID()))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class PublicBotControl(Base):
    __tablename__ = "public_bot_control"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_public_bot_control_singleton"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    paused: Mapped[bool] = mapped_column(Boolean)


class PublicBotAudit(UUIDMixin, Base):
    __tablename__ = "public_bot_audit"

    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    paused: Mapped[bool]
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class VisitorLead(UUIDMixin, Base):
    __tablename__ = "visitor_leads"
    __table_args__ = (
        UniqueConstraint("bot_id", "session_hash", name="uq_lead_bot_session"),
        CheckConstraint(
            "source_channel IS NULL OR "
            "source_channel IN ('hosted', 'widget', 'whatsapp')",
            name="ck_lead_source_channel",
        ),
        Index("ix_leads_bot_created", "bot_id", "created_at"),
    )
    bot_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("bots.id", ondelete="CASCADE"))
    session_hash: Mapped[str] = mapped_column(String(64))
    source_channel: Mapped[str | None] = mapped_column(String(16))
    source_origin: Mapped[str | None] = mapped_column(String(2048))
    answers: Mapped[list] = mapped_column(JSONB, server_default="[]")
    name: Mapped[str] = mapped_column(String(100))
    email: Mapped[str | None] = mapped_column(String(255))
    phone: Mapped[str | None] = mapped_column(String(32))
    message: Mapped[str | None] = mapped_column(String(500))
    needs_follow_up: Mapped[bool] = mapped_column(Boolean, server_default="true")
    followup_stage: Mapped[str | None] = mapped_column(String(16))
    owner_note: Mapped[str | None] = mapped_column(String(1000))
    remind_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    @classmethod
    def expiry(cls):
        # Older requests were consented to for seven days only.
        return func.coalesce(cls.expires_at, cls.created_at + timedelta(days=7))

    consented_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Appointment(UUIDMixin, Base):
    __tablename__ = "appointments"
    __table_args__ = (
        Index(
            "ix_appointments_bot_start",
            "bot_id",
            "starts_at",
            unique=True,
            postgresql_where=text("outcome IS DISTINCT FROM 'cancelled'"),
        ),
    )

    bot_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("bots.id", ondelete="CASCADE"))
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    name: Mapped[str | None]
    email: Mapped[str | None]
    topic: Mapped[str | None]
    channel: Mapped[str | None]
    session_key: Mapped[str | None] = mapped_column(unique=True)
    cancellation_reason: Mapped[str | None] = mapped_column(String(1000))
    outcome: Mapped[str | None] = mapped_column(String(16))
    owner_note: Mapped[str | None] = mapped_column(String(1000))
    contacted: Mapped[bool] = mapped_column(default=False)
