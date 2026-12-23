import uuid
from datetime import UTC, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, BackgroundTasks, Request
from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy import select

from app.api.routers.hosted import Database, HostedLink, Owner, owner_bot
from app.api.routers.widget import WidgetSite, widget_client
from app.core.exceptions import AppException
from app.core.rate_limit import rate_limit
from app.models.hosted import Appointment
from app.services.appointments import DURATION, RETENTION, Booking, reserve
from app.services.hosted_chat import public_target

router = APIRouter(tags=["appointments"])


class Opening(BaseModel):
    starts_at: AwareDatetime
    count: int = Field(ge=1, le=8)
    weeks: int = Field(1, ge=1, le=12)


class LinkBooking(Booking, HostedLink):
    pass


class WidgetBooking(Booking, WidgetSite):
    pass


@router.post("/hosted/book")
async def book_link(
    data: LinkBooking, request: Request, db: Database, tasks: BackgroundTasks
):
    client = request.client.host if request.client else "unknown"
    await rate_limit("folio:book:request", client, 30, 60)
    return await reserve(db, await public_target(db, data.slug), data, client, tasks)


@router.post("/hosted/widget/{public_id}/book")
async def book_widget(
    public_id: uuid.UUID,
    data: WidgetBooking,
    request: Request,
    db: Database,
    tasks: BackgroundTasks,
):
    client = widget_client(request)
    await rate_limit("folio:book:request", client, 30, 60)
    target = await public_target(db, public_id, widget_origin=data.origin)
    return await reserve(db, target, data, client, tasks)


@router.get("/bot/appointments")
async def schedule(db: Database, owner: Owner):
    bot = await owner_bot(db, owner)
    now = datetime.now(UTC)
    slots = await db.scalars(
        select(Appointment)
        .where(
            Appointment.bot_id == bot.id,
            Appointment.starts_at > now - RETENTION,
            (Appointment.starts_at > now) | Appointment.email.is_not(None),
        )
        .order_by(Appointment.starts_at)
    )
    return [
        dict(
            id=s.id,
            starts_at=s.starts_at,
            name=s.name,
            email=s.email,
            topic=s.topic,
            channel=s.channel,
            contacted=s.contacted,
            outcome=s.outcome,
            owner_note=s.owner_note,
            cancellation_reason=s.cancellation_reason,
        )
        for s in slots
    ]


@router.post("/bot/appointments", status_code=201)
async def offer(data: Opening, db: Database, owner: Owner):
    bot = await owner_bot(db, owner, lock=True)
    now = datetime.now(UTC)
    start = data.starts_at.astimezone(UTC)
    zone = ZoneInfo(bot.booking_zone or owner.time_zone or "UTC")
    local = start.astimezone(zone)
    starts = []
    for week in range(data.weeks):
        wall = local + timedelta(weeks=week)
        instant = wall.astimezone(UTC) if week else start
        if instant.astimezone(zone).replace(tzinfo=None) != wall.replace(tzinfo=None):
            raise AppException(
                "A recurring time falls inside a daylight saving change.", 422
            )
        starts.extend(instant + i * DURATION for i in range(data.count))
    end = starts[-1] + DURATION
    if start <= now or end > now + timedelta(days=91):
        raise AppException("Choose a future time within the next 90 days.", 422)
    times = list(
        await db.scalars(
            select(Appointment.starts_at).where(
                Appointment.bot_id == bot.id,
                Appointment.outcome.is_distinct_from("cancelled"),
                Appointment.starts_at > now - DURATION,
            )
        )
    )
    if len(times) + len(starts) > 100:
        raise AppException("You can schedule up to 100 upcoming appointments.", 409)
    if any(abs(time - opening) < DURATION for time in times for opening in starts):
        raise AppException("This overlaps an existing time. Choose another start.", 409)
    db.add_all(Appointment(bot_id=bot.id, starts_at=opening) for opening in starts)
    await db.commit()
    return {"added": len(starts)}


class FollowUp(BaseModel):
    contacted: bool


async def owned_slot(db, owner, slot_id):
    bot = await owner_bot(db, owner)
    slot = await db.scalar(
        select(Appointment)
        .where(Appointment.bot_id == bot.id, Appointment.id == slot_id)
        .with_for_update()
    )
    if not slot:
        raise AppException("Appointment not found.", 404)
    return slot


@router.put("/bot/appointments/{slot_id}")
async def follow_up(slot_id: uuid.UUID, data: FollowUp, db: Database, owner: Owner):
    slot = await owned_slot(db, owner, slot_id)
    if not slot.email:
        raise AppException("This time is still open.", 409)
    slot.contacted = data.contacted
    await db.commit()
    return {"contacted": data.contacted}


@router.delete("/bot/appointments/{slot_id}")
async def remove(slot_id: uuid.UUID, db: Database, owner: Owner, booked: bool = False):
    slot = await owned_slot(db, owner, slot_id)
    if bool(slot.email) != booked:
        raise AppException("This time has changed. Refresh your schedule.", 409)
    await db.delete(slot)
    await db.commit()
    return {"removed": True}


class BookingChange(BaseModel):
    expected: AwareDatetime
    move_to: AwareDatetime | None = None
    outcome: Literal["confirmed", "completed", "no-show", "cancelled"] | None = None
    note: str | None = Field(None, max_length=1000)
    cancellation_reason: str = Field("", max_length=1000)


@router.patch("/bot/appointments/{slot_id}")
async def manage_booking(
    slot_id: uuid.UUID, data: BookingChange, db: Database, owner: Owner
):
    bot = await owner_bot(db, owner, lock=True)
    slot = await owned_slot(db, owner, slot_id)
    now = datetime.now(UTC)
    if (
        not slot.email
        or slot.starts_at != data.expected
        or slot.starts_at <= now - RETENTION
        or slot.outcome == "cancelled"
    ):
        raise AppException("This booking has changed. Refresh your schedule.", 409)
    if data.move_to:
        start = data.move_to.astimezone(UTC)
        if (
            slot.starts_at <= now
            or start <= now
            or start > now + timedelta(days=90)
            or data.outcome
        ):
            raise AppException("Choose a future time in the next 90 days.", 422)
        other = await db.scalar(
            select(Appointment.id).where(
                Appointment.bot_id == bot.id,
                Appointment.id != slot.id,
                Appointment.outcome.is_distinct_from("cancelled"),
                Appointment.starts_at > start - DURATION,
                Appointment.starts_at < start + DURATION,
            )
        )
        if other:
            raise AppException(
                "That time overlaps an existing slot. Choose an unused time.", 409
            )
        slot.starts_at = start
        slot.contacted = False
        slot.outcome = None
    elif data.outcome:
        if (data.outcome in ("completed", "no-show")) != (slot.starts_at <= now):
            raise AppException("Select a valid outcome for this time.", 422)
        if data.outcome == "cancelled":
            if not data.cancellation_reason.strip():
                raise AppException("Enter a cancellation reason.", 422)
            slot.cancellation_reason = data.cancellation_reason.strip()
            slot.session_key = None
        slot.outcome = data.outcome
        slot.contacted = True
    if data.note is not None:
        slot.owner_note = data.note.strip()
    await db.commit()
    return {"saved": True}
