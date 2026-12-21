"""Process each chat in order and retry delivery independently."""

import asyncio
import json
import logging
import time
from dataclasses import replace
from uuid import UUID

from redis.asyncio import Redis
from sqlalchemy import select

from app.core.config import settings
from app.core.database import AsyncSessionLocal, engine
from app.core.exceptions import AppException
from app.models.bot import Bot
from app.services.hosted_chat import SESSION_SECONDS, open_session, public_target
from app.services.whatsapp import READY, opted_out, revoke, send
from app.services.whatsapp_copy import say
from app.services.whatsapp_dialog import turn
from app.services.whatsapp_signup import binding
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)
POP = """
if redis.call('LINDEX',KEYS[1],0)~=ARGV[1] then return end
redis.call('LPOP',KEYS[1])
if redis.call('LLEN',KEYS[1])==0 then redis.call('ZREM',KEYS[2],ARGV[2])
else redis.call('ZADD',KEYS[2],ARGV[3],ARGV[2]) end
"""


async def active_target(db, message):
    slug = await db.scalar(
        select(Bot.hosted_slug).where(
            Bot.public_id == UUID(message["bot"]),
            Bot.whatsapp_phone_id == message["phone"],
            Bot.whatsapp_revision == UUID(message["revision"]),
        )
    )
    if not slug:
        return None
    try:
        target = await public_target(db, slug)
    except AppException as exc:
        if exc.status_code in (403, 404):
            return None
        raise
    if (
        str(target.bot.whatsapp_revision) != message["revision"]
        or str(target.bot.public_id) != message["bot"]
    ):
        return None
    return replace(target, whatsapp=True)


async def prepare(redis, db, chat, message, target, number):
    key = chat + ":state"
    state = json.loads(await redis.get(key) or "{}")
    if (
        not state
        or state.get("revision") != message["revision"]
        or state["key"] != target.session_key(state["session"])
        or not await redis.exists(state["key"])
    ):
        session = await open_session(target)
        state = {
            "session": session,
            "key": target.session_key(session),
            "revision": message["revision"],
        }
        await redis.set(key, json.dumps(state), ex=SESSION_SECONDS)
    if "answer" in message:
        return state["key"] == message["context"]
    state["timestamp"] = message["timestamp"]
    await redis.expire(state["key"], SESSION_SECONDS)
    try:
        text = message["text"]
        if message.get("audio"):
            from app.services.voice import transcribe
            from app.services.whatsapp_dialog import YES

            draft = state.get("draft", {})
            # Limit transcription cost independently from the chat model budget.
            budget = chat + ":voice:" + str(int(time.time()) // 3600)
            count = await redis.incr(budget)
            if count == 1:
                await redis.expire(budget, 3700)
            text = await transcribe(message, number) if count <= 12 else ""
            word = text.casefold().strip(" .!؟?۔")
            if opted_out(word):
                await revoke(db, message)
                await db.commit()
                await redis.set(chat + ":stop", int(time.time()), ex=8640000)
            elif (
                not text
                or word in YES
                or word == "yes alerts"
                or (draft and not draft.get("fields") and "slots" not in draft)
            ):
                text = ""
            if await redis.exists(chat + ":staff"):
                return False
        answer = (
            await turn(db, target, state, message["sender"], text, chat)
            if text or not message.get("audio")
            else say(state, "clarify")
        )
    except AppException:
        await db.rollback()
        answer = say(state, "wait")
    message.update(answer=answer, context=state["key"])
    message.pop("audio", None)
    message.pop("text", None)
    async with redis.pipeline(transaction=True) as pipe:
        # An echo may have cleared this draft while the model was running.
        pipe.eval(
            "if redis.call('EXISTS',KEYS[1])==0 then "
            "redis.call('SET',KEYS[2],ARGV[1],'EX',ARGV[2]) end",
            2,
            chat + ":staff",
            key,
            json.dumps(state),
            SESSION_SECONDS,
        )
        pipe.lset(chat + ":queue", 0, json.dumps(message))
        await pipe.execute()
    return True


async def handle(redis, chat, message):
    if (
        await redis.exists(chat + ":staff")
        or time.time() - message["timestamp"] >= 86400
    ):
        return
    async with AsyncSessionLocal() as db:
        target = await active_target(db, message)
        if not target:
            return
        phone, number = await binding(db, target.bot)
        if not number or phone != message["phone"] or str(number.bot) != message["bot"]:
            return
        if not await prepare(
            redis, db, chat, message, target, number
        ) or await redis.exists(chat + ":staff"):
            return
        current = await active_target(db, message)
        if (
            not current
            or current.session_key(
                json.loads(await redis.get(chat + ":state"))["session"]
            )
            != message["context"]
        ):
            return
    if time.time() - message["timestamp"] < 86400 and not await redis.exists(
        chat + ":staff"
    ):
        await send(message["phone"], number, message["sender"], message["answer"])


async def process_chat(redis, chat):
    lock = redis.lock(chat + ":lock", timeout=180, blocking=False)
    if not await lock.acquire():
        return
    try:
        queue = chat + ":queue"
        raw = await redis.lindex(queue, 0)
        if not raw:
            await redis.eval(
                "if redis.call('LLEN',KEYS[1])==0 then "
                "redis.call('ZREM',KEYS[2],ARGV[1]) end",
                2,
                queue,
                READY,
                chat,
            )
            return
        message = json.loads(raw)
        issue = "folio:wa:issue:" + message["bot"]
        try:
            async with asyncio.timeout(125):
                await handle(redis, chat, message)
        except Exception as exc:
            logger.warning("WhatsApp processing failed (%s)", type(exc).__name__)
            await redis.set(issue, 1, ex=3600)
            raw = await redis.lindex(queue, 0)
            if not raw:
                return
            message = json.loads(raw)
            count = message.get("attempts", 0) + 1
            if count < 5:
                message["attempts"] = count
                async with redis.pipeline(transaction=True) as pipe:
                    pipe.lset(queue, 0, json.dumps(message))
                    pipe.zadd(READY, {chat: time.time() + 3**count})
                    await pipe.execute()
                return
        else:
            raw = json.dumps(message)
        await redis.eval(POP, 2, queue, READY, raw, chat, time.time())
    finally:
        await lock.release()


async def drain():
    try:
        async with Redis.from_url(settings.REDIS_URL, decode_responses=True) as redis:
            chats = await redis.zrangebyscore(READY, 0, time.time(), start=0, num=4)
            await asyncio.gather(*(process_chat(redis, chat) for chat in chats))
    finally:
        await engine.dispose()


@celery_app.task(ignore_result=True)
def process_inbox():
    asyncio.run(drain())


async def deliver(db, redis, key):
    from datetime import UTC, datetime

    import httpx

    from app.models.hosted import Appointment
    from app.services.care import due, stamp
    from app.services.whatsapp import digest, template
    from app.services.whatsapp_signup import cipher

    slot = await db.scalar(
        select(Appointment)
        .where(Appointment.id == key)
        .with_for_update(skip_locked=True)
    )
    if not slot or not slot.care.get("recipient"):
        return
    bot = await db.get(Bot, slot.bot_id)
    info = slot.care
    prefs = bot.automation
    kind = due(slot, prefs, datetime.now(UTC))
    if (
        not kind
        or str(bot.whatsapp_revision) != info["revision"]
        or not bot.whatsapp_phone_id
    ):
        return
    phone = bot.whatsapp_phone_id
    target = await active_target(
        db, dict(bot=str(bot.public_id), phone=phone, revision=info["revision"])
    )
    if not target or target.bot.id != bot.id:
        return
    linked, number = await binding(db, bot)
    if not number or linked != phone or number.bot != bot.public_id:
        return
    sender = cipher().decrypt(info["recipient"].encode()).decode()
    chat = info["chat"]
    if chat != "folio:wa:" + digest(f"{phone}:{bot.public_id}:{sender}"):
        return
    if int(await redis.get(chat + ":stop") or 0) >= info[
        "consent"
    ] or await redis.exists(chat + ":staff", chat + ":queue"):
        return
    attempts = info.get(kind, {}).get("attempts", 0) + 1
    # Suppress replay if the worker dies after provider acceptance but before commit.
    guard = f"folio:wa:delivery:{key}:{kind}:{attempts}"
    if not await redis.set(guard, 1, nx=True, ex=8640000):
        return
    record = dict(attempts=attempts, closed=True)
    try:
        ok = await template(
            phone,
            number,
            sender,
            prefs[kind],
            prefs["locale"],
            stamp(slot.starts_at, prefs["zone"]),
            info["code"],
        )
    except (httpx.HTTPError, ValueError) as exc:
        ok = False
        if isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout) or (
            isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429
        ):
            record.update(closed=attempts >= 5, retry=time.time() + 60 * 2**attempts)
    slot.care = {**info, kind: {**record, "accepted": ok}}
    await db.commit()
    if not ok:
        await redis.set("folio:wa:issue:" + str(bot.public_id), 1, ex=3600)


async def sweep():
    from datetime import UTC, datetime, timedelta

    from app.models.hosted import Appointment

    now = datetime.now(UTC)

    try:
        async with (
            Redis.from_url(settings.REDIS_URL, decode_responses=True) as redis,
            AsyncSessionLocal() as db,
        ):
            keys = list(
                await db.scalars(
                    select(Appointment.id).where(
                        Appointment.care["recipient"].astext.is_not(None),
                        Appointment.starts_at.between(
                            now - timedelta(days=7), now + timedelta(days=7)
                        ),
                        (
                            (Appointment.starts_at > now)
                            & Appointment.care["reminder"][
                                "closed"
                            ].astext.is_distinct_from("true")
                        )
                        | (
                            (Appointment.care["attendance"].astext == "missed")
                            & Appointment.care["missed"][
                                "closed"
                            ].astext.is_distinct_from("true")
                        ),
                    )
                )
            )
            await db.rollback()
            for key in keys:
                try:
                    async with db.begin():
                        await deliver(db, redis, key)
                except Exception as exc:
                    logger.warning(
                        "Appointment delivery failed (%s)", type(exc).__name__
                    )
    finally:
        await engine.dispose()


@celery_app.task(ignore_result=True)
def appointment_care():
    asyncio.run(sweep())
