import uuid
from datetime import UTC, datetime, timedelta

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
        )
        for s in slots
    ]


@router.post("/bot/appointments", status_code=201)
async def offer(data: Opening, db: Database, owner: Owner):
    bot = await owner_bot(db, owner, lock=True)
    now = datetime.now(UTC)
    start = data.starts_at.astimezone(UTC)
    end = start + DURATION * data.count
    if start <= now or end > now + timedelta(days=91):
        raise AppException("Choose a future time within the next 90 days.", 422)
    times = list(
        await db.scalars(
            select(Appointment.starts_at).where(
                Appointment.bot_id == bot.id, Appointment.starts_at > now - DURATION
            )
        )
    )
    if len(times) + data.count > 100:
        raise AppException("You can schedule up to 100 upcoming appointments.", 409)
    if any(start - DURATION < time < end for time in times):
        raise AppException("This overlaps an existing time. Choose another start.", 409)
    db.add_all(
        Appointment(bot_id=bot.id, starts_at=start + i * DURATION)
        for i in range(data.count)
    )
    await db.commit()
    return {"added": data.count}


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
