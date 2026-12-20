import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, UUIDMixin


class SubscriptionPeriod(UUIDMixin, Base):
    __tablename__ = "subscription_periods"
    __table_args__ = (
        CheckConstraint(
            "questions > 0 AND used >= 0 AND prepaid >= 0 "
            "AND prepaid_used >= 0 AND used <= questions "
            "AND prepaid_used <= prepaid",
            name="ck_period_capacity",
        ),
        CheckConstraint("ends_at > starts_at", name="ck_period_dates"),
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    plan: Mapped[str] = mapped_column(String(32))
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    questions: Mapped[int] = mapped_column(Integer)
    used: Mapped[int] = mapped_column(Integer, server_default="0")
    prepaid: Mapped[int] = mapped_column(Integer, server_default="0")
    prepaid_used: Mapped[int] = mapped_column(Integer, server_default="0")


class QuestionReservation(UUIDMixin, Base):
    __tablename__ = "question_reservations"
    period_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("subscription_periods.id", ondelete="CASCADE"), index=True
    )
    bucket: Mapped[str] = mapped_column(String(16))
    state: Mapped[str] = mapped_column(String(16), server_default="pending")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class PaymentVerification(UUIDMixin, Base):
    __tablename__ = "payment_verifications"
    __table_args__ = (UniqueConstraint("reference", name="uq_payment_reference"),)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE")
    )
    period_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("subscription_periods.id", ondelete="CASCADE")
    )
    reference: Mapped[str] = mapped_column(String(160))
    verified_by: Mapped[str] = mapped_column(String(120))
    amount_pkr: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(16))
    questions: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
