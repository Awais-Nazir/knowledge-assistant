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
from app.services.whatsapp import READY, send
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


async def prepare(redis, db, chat, message, target):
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
    await redis.expire(state["key"], SESSION_SECONDS)
    try:
        answer = await turn(db, target, state, message["sender"], message["text"], chat)
    except AppException:
        await db.rollback()
        answer = say(state, "wait")
    message.update(answer=answer, context=state["key"])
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
        if not await prepare(redis, db, chat, message, target) or await redis.exists(
            chat + ":staff"
        ):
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
