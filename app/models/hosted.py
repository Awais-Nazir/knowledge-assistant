import uuid
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, Text, func
from sqlalchemy.dialects.postgresql import ARRAY, UUID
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
