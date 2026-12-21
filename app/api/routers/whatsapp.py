import hmac
import json
import secrets
import uuid

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, select, update

from app.api.routers.hosted import Database, Owner, PublishRequest, owner_bot
from app.core.config import settings
from app.core.exceptions import AppException
from app.models.bot import Bot, WhatsAppLink
from app.services.hosted_chat import public_bots_paused, public_target
from app.services.whatsapp import (
    Number,
    display_number,
    enqueue,
    inbound,
    numbers,
    opted_out,
    revoke,
    signed,
)
from app.services.whatsapp_signup import (
    Signup,
    binding,
    call,
    conflict,
    connect,
    credential,
    options,
)

router = APIRouter(tags=["WhatsApp"])


@router.get("/webhooks/whatsapp")
async def challenge(request: Request):
    params = request.query_params
    token = settings.WHATSAPP_VERIFY_TOKEN.get_secret_value()
    if (
        not token
        or params.get("hub.mode") != "subscribe"
        or not hmac.compare_digest(
            token.encode(), params.get("hub.verify_token", "").encode()
        )
    ):
        raise AppException("Verification failed.", 403)
    return PlainTextResponse(params.get("hub.challenge", ""))


async def lifecycle(db, payload):
    # Account updates use the partner ID on the entry, unlike message events.
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            if (
                change.get("field") == "account_update"
                and value.get("event") == "PARTNER_REMOVED"
            ):
                waba = value["waba_info"]["waba_id"]
                row = (
                    await db.execute(
                        select(Bot, WhatsAppLink)
                        .join(WhatsAppLink, WhatsAppLink.bot == Bot.public_id)
                        .where(WhatsAppLink.waba == waba)
                        .with_for_update()
                    )
                ).first()
                if row:
                    bot, link = row
                    if entry.get("time") and int(entry["time"]) < int(
                        link.created_at.timestamp()
                    ):
                        continue
                    bot.whatsapp_phone_id = bot.whatsapp_revision = None
                    await db.delete(link)
                    async with Redis.from_url(settings.REDIS_URL) as redis:
                        await redis.delete(f"folio:wa:staff:{bot.public_id}")
            elif change.get("field") == "history":
                # Only retain progress. Ignore all historical threads and media.
                for chunk in value.get("history", []):
                    progress = chunk.get("metadata", {}).get("progress")
                    if any(e.get("code") == 2593109 for e in chunk.get("errors", [])):
                        progress = -1
                    if isinstance(progress, int) and -1 <= progress <= 100:
                        await db.execute(
                            update(WhatsAppLink)
                            .where(
                                WhatsAppLink.waba == entry.get("id"),
                                WhatsAppLink.phone
                                == value.get("metadata", {}).get("phone_number_id"),
                                WhatsAppLink.coexist.is_(True),
                            )
                            .values(
                                sync_progress=func.greatest(
                                    WhatsAppLink.sync_progress, progress
                                )
                            )
                        )


@router.post("/webhooks/whatsapp")
async def receive(request: Request, db: Database):
    body = bytearray()
    async for part in request.stream():
        if len(body) + len(part) > 5 * 1024 * 1024:
            raise AppException("Payload too large.", 413)
        body.extend(part)
    if not signed(body, request.headers.get("x-hub-signature-256", "")):
        raise AppException("Signature invalid.", 403)
    try:
        payload = json.loads(body)
        if payload.get("object") != "whatsapp_business_account":
            return {"ok": True}
        await lifecycle(db, payload)
        configured = numbers()
        ids = {
            e.get("id")
            for e in payload.get("entry", [])
            if isinstance(e.get("id"), str)
        }
        if ids:
            for link in await db.scalars(
                select(WhatsAppLink).where(WhatsAppLink.waba.in_(ids))
            ):
                if not conflict(link):
                    configured[link.phone] = Number(
                        bot=link.bot,
                        waba=link.waba,
                        display=link.display,
                        token="",
                        linked_at=int(link.created_at.timestamp()),
                    )
        messages = list(inbound(payload, configured))
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise AppException("Invalid event.", 400) from None
    if messages:
        try:
            async with Redis.from_url(settings.REDIS_URL) as redis:
                for message in messages:
                    if message.get("failed"):
                        await redis.set(f"folio:wa:issue:{message['bot']}", 1, ex=3600)
                        continue
                    if message.get("echo"):
                        await enqueue(redis, message)
                        continue
                    if opted_out(message["text"]):
                        await revoke(db, message)
                    revision = await db.scalar(
                        select(Bot.whatsapp_revision).where(
                            Bot.public_id == uuid.UUID(message["bot"]),
                            Bot.whatsapp_phone_id == message["phone"],
                            Bot.hosted_link_enabled.is_(True),
                            Bot.is_enabled.is_(True),
                        )
                    )
                    if revision:
                        message["revision"] = str(revision)
                        if await enqueue(redis, message) < 0:
                            raise AppException("Inbox busy.", 503)
        except RedisError:
            raise AppException("Inbox unavailable.", 503) from None
    return {"ok": True}


@router.post("/bot/whatsapp/start")
async def start(db: Database, owner: Owner):
    bot = await owner_bot(db, owner)
    if not options():
        raise AppException("Self-service signup is unavailable.", 409)
    nonce = secrets.token_urlsafe(32)
    async with Redis.from_url(settings.REDIS_URL) as redis:
        await redis.set(f"folio:wa:signup:{bot.public_id}:{nonce}", 1, ex=900)
    return {"nonce": nonce}


@router.post("/bot/whatsapp/connect")
async def finish(data: Signup, db: Database, owner: Owner):
    bot = await owner_bot(db, owner, lock=True)
    async with Redis.from_url(settings.REDIS_URL) as redis:
        if not options() or not await redis.getdel(
            f"folio:wa:signup:{bot.public_id}:{data.nonce}"
        ):
            raise AppException("Signup expired. Start again.", 409)
    await connect(db, bot, data)
    return {"ok": True}


@router.delete("/bot/whatsapp")
async def disconnect(db: Database, owner: Owner):
    bot = await owner_bot(db, owner, lock=True)
    link = await db.get(WhatsAppLink, bot.public_id)
    if not link:
        raise AppException("Ask the administrator to remove manual connections.", 409)
    unsubscribed = False
    try:
        # With manual mappings, the WABA may have another subscriber number.
        if not numbers():
            unsubscribed = bool(
                (
                    await call(
                        "DELETE",
                        link.waba + "/subscribed_apps",
                        credential(link).token.get_secret_value(),
                    )
                ).get("success")
            )
    except AppException:
        pass
    bot.whatsapp_phone_id = bot.whatsapp_revision = None
    await db.delete(link)
    await db.commit()
    async with Redis.from_url(settings.REDIS_URL) as redis:
        await redis.delete(
            f"folio:wa:issue:{bot.public_id}", f"folio:wa:staff:{bot.public_id}"
        )
    return {"unsubscribed": unsubscribed}


async def status(db, bot, display=None):
    link = await db.get(WhatsAppLink, bot.public_id)
    issue = False
    staff = []
    try:
        phone, number = await binding(db, bot)
    except AppException:
        phone = number = None
        issue = True
    if phone and not display:
        try:
            display = await display_number(phone, number)
        except (httpx.HTTPError, ValueError, KeyError):
            issue = True
    if phone:
        async with Redis.from_url(settings.REDIS_URL) as redis:
            if link and link.coexist:
                staff = [
                    json.loads(x)
                    for x in await redis.lrange(
                        f"folio:wa:staff:{bot.public_id}", 0, 19
                    )
                ]
            issue = issue or bool(await redis.exists(f"folio:wa:issue:{bot.public_id}"))
    return {
        "voice": bool(settings.WHATSAPP_VOICE and settings.OPENAI_API_KEY),
        "paused": await public_bots_paused(db),
        "number": display or (link.display if link else None),
        "signup": options() if link or not phone else None,
        "embedded": bool(link),
        "incomplete": bool(link and not phone),
        "coexist": bool(link and link.coexist),
        "staff": staff,
        "sync_progress": link.sync_progress if link else None,
        "workspace": str(bot.public_id),
        "configured": bool(phone or link),
        "enabled": bool(bot.whatsapp_phone_id),
        "linked": bool(phone and phone == bot.whatsapp_phone_id),
        "published": bool(bot.hosted_link_enabled and bot.is_enabled),
        "capture": bool(bot.lead_capture_enabled),
        "issue": issue,
    }


@router.get("/bot/whatsapp")
async def read_settings(db: Database, owner: Owner):
    return await status(db, await owner_bot(db, owner))


@router.put("/bot/whatsapp")
async def change(data: PublishRequest, db: Database, owner: Owner):
    bot = await owner_bot(db, owner, lock=True)
    phone, number = await binding(db, bot) if data.enabled else (None, None)
    display = None
    if data.enabled:
        if not phone or not bot.hosted_slug:
            raise AppException(
                "Connect a number and publish your chat link first.", 409
            )
        await public_target(db, bot.hosted_slug)
        try:
            display = await display_number(phone, number)
        except (httpx.HTTPError, ValueError, KeyError):
            raise AppException(
                "Meta could not verify this number. Check permissions and token.",
                422,
            ) from None
    bot.whatsapp_phone_id = phone if data.enabled else None
    bot.whatsapp_revision = uuid.uuid4() if data.enabled else None
    result = await status(db, bot, display)
    await db.commit()
    return result
