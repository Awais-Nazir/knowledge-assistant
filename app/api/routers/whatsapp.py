import hmac
import json
import uuid

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select

from app.api.routers.hosted import Database, Owner, PublishRequest, owner_bot
from app.core.config import settings
from app.core.exceptions import AppException
from app.models.bot import Bot
from app.services.hosted_chat import public_bots_paused, public_target
from app.services.whatsapp import display_number, enqueue, inbound, numbers, signed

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


@router.post("/webhooks/whatsapp")
async def receive(request: Request, db: Database):
    body = bytearray()
    async for part in request.stream():
        if len(body) + len(part) > 1024 * 1024:
            raise AppException("Payload too large.", 413)
        body.extend(part)
    if not signed(body, request.headers.get("x-hub-signature-256", "")):
        raise AppException("Signature invalid.", 403)
    try:
        messages = list(inbound(json.loads(body), numbers()))
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise AppException("Invalid event.", 400) from None
    if messages:
        try:
            async with Redis.from_url(settings.REDIS_URL) as redis:
                for message in messages:
                    if message.get("failed"):
                        await redis.set(f"folio:wa:issue:{message['bot']}", 1, ex=3600)
                        continue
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


def binding(bot):
    return next(
        ((key, item) for key, item in numbers().items() if item.bot == bot.public_id),
        (None, None),
    )


async def status(db, bot, display=None):
    phone, number = binding(bot)
    issue = False
    if phone and not display:
        try:
            display = await display_number(phone, number)
        except (httpx.HTTPError, ValueError, KeyError):
            issue = True
    if phone:
        async with Redis.from_url(settings.REDIS_URL) as redis:
            issue = issue or bool(await redis.exists(f"folio:wa:issue:{bot.public_id}"))
    return {
        "paused": await public_bots_paused(db),
        "number": display,
        "workspace": str(bot.public_id),
        "configured": bool(phone),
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
    phone, number = binding(bot)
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
