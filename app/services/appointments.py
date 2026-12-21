import logging
import uuid
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from typing import Annotated

from fastapi import BackgroundTasks
from pydantic import BaseModel, EmailStr, StringConstraints
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import AppException
from app.core.rate_limit import rate_limit
from app.models.hosted import Appointment
from app.services.email import email_ready, send_email, sender_for
from app.services.hosted_chat import HostedTarget, session_history

DURATION = timedelta(minutes=30)
RETENTION = timedelta(days=7)


class Booking(BaseModel):
    slot: uuid.UUID
    session: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{43}$")]
    name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)
    ]
    email: EmailStr
    topic: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)
    ]


async def availability(db: AsyncSession, target: HostedTarget):
    rows = await db.execute(
        select(Appointment.id, Appointment.starts_at)
        .where(
            Appointment.bot_id == target.bot.id,
            Appointment.starts_at > datetime.now(UTC),
            Appointment.email.is_(None),
        )
        .order_by(Appointment.starts_at)
        .limit(100)
    )
    return [{"id": key, "starts_at": start} for key, start in rows]


def notify_owner(email: str):
    try:
        message = EmailMessage()
        message["From"] = sender_for()
        message["To"] = email
        message["Subject"] = "New appointment in Folio"
        message.set_content(
            "A visitor reserved a time. Open your schedule to send meeting details.\n"
            f"{settings.FRONTEND_URL.rstrip('/')}/dashboard/appointments"
        )
        send_email(message)
    except Exception:
        logging.getLogger(__name__).error("Appointment alert delivery failed")


async def reserve(
    db: AsyncSession,
    target: HostedTarget,
    data: Booking,
    client: str,
    tasks: BackgroundTasks,
    care=None,
):
    await rate_limit("folio:booking", f"{target.bot.id}:{client}", 5, 3600)
    key = target.session_key(data.session)
    async with session_history(key):
        existing = await db.scalar(
            select(Appointment).where(Appointment.session_key == key)
        )
        if existing:
            if existing.id == data.slot:
                return {"starts_at": existing.starts_at}
            raise AppException("You already booked a time in this chat.", 409)
        slot = await db.scalar(
            select(Appointment)
            .where(
                Appointment.bot_id == target.bot.id,
                Appointment.id == data.slot,
                Appointment.email.is_(None),
            )
            .with_for_update()
        )
        if not slot or slot.starts_at <= datetime.now(UTC):
            raise AppException(
                "This time is no longer available. Choose another time.",
                409,
                "SLOT_TAKEN",
            )
        slot.name, slot.email, slot.topic = data.name, data.email, data.topic
        slot.session_key, slot.channel = key, target.surface
        slot.care = care or {}
        start = slot.starts_at
        await db.commit()
        if email_ready():
            tasks.add_task(notify_owner, target.alert_email)
        return {"starts_at": start}
