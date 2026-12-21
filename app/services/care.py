"""Manage only the sender's identified reservation, including across sessions."""

from datetime import UTC, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.models.hosted import Appointment
from app.services.whatsapp_copy import say
from app.services.whatsapp_signup import cipher


def stamp(dt, zone="Asia/Karachi"):
    return dt.astimezone(ZoneInfo(zone)).strftime("%d %b %Y, %I:%M %p %Z (%z)")


def commands(code):
    return f"\nCONFIRM {code} · CANCEL {code} · RESCHEDULE {code}"


def details(target, state, sender, chat, consent):
    info = dict(
        chat=chat,
        revision=str(target.bot.whatsapp_revision),
        code=state["draft"]["slot"].replace("-", "")[:10],
    )
    if consent:
        info.update(
            recipient=cipher().encrypt(sender.encode()).decode(),
            consent=state["timestamp"],
        )
    return info


async def manage(db, target, state, chat, word, profile):
    from app.services.whatsapp_dialog import YES, offer

    draft = state.get("draft", {})
    pending = draft.get("action")
    if pending and "slots" in draft:
        return None
    if pending:
        if word not in YES:
            return draft["summary"]
        action, code = pending, draft["code"]
    else:
        aliases = {
            "تصدیق": "confirm",
            "منسوخ": "cancel",
            "وقت بدلیں": "reschedule",
            "دوبارہ بکنگ": "rebook",
            "waqt badlein": "reschedule",
            "dobara book": "rebook",
            "cancel appointment": "cancel",
            "reschedule appointment": "reschedule",
            "confirm appointment": "confirm",
        }
        parts = aliases.get(word, word).split()
        if (
            not parts
            or parts[0] not in ("confirm", "cancel", "reschedule", "rebook")
            or draft
        ):
            return None
        if len(parts) > 2:
            return None
        action = parts[0]
        code = parts[1] if len(parts) == 2 else ""
    now = datetime.now(UTC)
    bot = target.bot
    rows = await db.scalars(
        select(Appointment)
        .where(
            Appointment.bot_id == bot.id,
            Appointment.care["chat"].astext == chat,
            Appointment.care["revision"].astext == str(bot.whatsapp_revision),
            Appointment.starts_at > now - timedelta(days=7),
        )
        .order_by(Appointment.id)
        .with_for_update()
    )
    matches = [
        s
        for s in rows
        if (not code or s.care["code"] == code)
        and (
            s.starts_at > now
            if action != "rebook"
            else s.care.get("attendance") == "missed" and not s.care.get("replacement")
        )
    ]
    if len(matches) != 1:
        state.pop("draft", None)
        return (
            say(state, "changed")
            if not matches
            else "\n".join(
                stamp(s.starts_at, state["zone"]) + " " + s.care["code"]
                for s in matches
            )
            + "\n"
            + action.upper()
            + " + code"
        )
    old = matches[0]
    label = stamp(old.starts_at, state["zone"])
    if not pending:
        if action in ("reschedule", "rebook"):
            answer = await offer(db, target, state, profile)
            if "draft" in state:
                state["draft"].update(action=action, code=old.care["code"], old=label)
            return answer
        summary = action.upper() + " · " + label + "\n" + say(state, "confirm")
        state["draft"] = dict(action=action, code=old.care["code"], summary=summary)
        return summary
    state.pop("draft")
    if action == "confirm":
        old.care = {**old.care, "confirmed": True}
    else:
        if action != "cancel":
            dest = await db.scalar(
                select(Appointment)
                .where(
                    Appointment.bot_id == bot.id,
                    Appointment.id == UUID(draft["slot"]),
                    Appointment.email.is_(None),
                )
                .with_for_update()
            )
            if not dest or dest.starts_at <= datetime.now(UTC):
                return say(state, "taken")
            dest.name, dest.email, dest.topic, dest.channel = (
                old.name,
                old.email,
                old.topic,
                old.channel,
            )
            dest.care = {
                k: v
                for k, v in old.care.items()
                if k in ("chat", "revision", "consent", "recipient", "recovered")
            }
            dest.care["code"] = dest.id.hex[:10]
            dest.care["changed"] = int(now.timestamp())
            label = stamp(dest.starts_at, state["zone"]) + commands(dest.care["code"])
            if action == "rebook":
                old.care = {**old.care, "replacement": True}
                dest.care["recovered"] = True
            session = old.session_key
            old.session_key = None
            await db.flush()
            dest.session_key = session
            state["booked"] = True
        if action != "rebook":
            opening = Appointment(bot_id=bot.id, starts_at=old.starts_at)
            await db.delete(old)
            await db.flush()
            db.add(opening)
    await db.commit()
    if action == "cancel":
        state.pop("booked", None)
        return say(state, "cancelled_visit") + " · " + label
    return say(state, "booked") + " · " + label


def due(slot, prefs, now):
    delta = slot.starts_at - now
    hours = timedelta(hours=prefs.get("hours", 24))
    if (
        timedelta(0) < delta <= hours
        and datetime.fromtimestamp(slot.care.get("changed", slot.care["consent"]), UTC)
        < slot.starts_at - hours
    ):
        kind = "reminder"
    elif (
        -timedelta(days=7) < delta <= -timedelta(minutes=30)
        and slot.care.get("attendance") == "missed"
        and not slot.care.get("replacement")
    ):
        kind = "missed"
    else:
        return
    record = slot.care.get(kind, {})
    if (
        prefs.get(kind)
        and not record.get("closed")
        and record.get("retry", 0) <= now.timestamp()
    ):
        return kind
