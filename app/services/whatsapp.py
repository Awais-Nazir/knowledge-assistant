"""Meta Cloud API transport."""

import hashlib
import hmac
import json
import re
import time
from uuid import UUID

import httpx
from pydantic import BaseModel, SecretStr, ValidationError

from app.core.config import settings


class Number(BaseModel):
    linked_at: int = 0
    waba: str | None = None
    display: str = ""
    bot: UUID
    token: SecretStr


def numbers():
    if not (
        settings.WHATSAPP_APP_SECRET.get_secret_value()
        and settings.WHATSAPP_VERIFY_TOKEN.get_secret_value()
    ):
        return {}
    try:
        raw = json.loads(settings.WHATSAPP_NUMBERS.get_secret_value())
        if not isinstance(raw, dict):
            return {}
        result = {phone: Number.model_validate(value) for phone, value in raw.items()}
        if len({item.bot for item in result.values()}) != len(result):
            return {}
        if any(
            not re.fullmatch(r"[0-9]{5,32}", phone)
            or not item.token.get_secret_value().strip()
            for phone, item in result.items()
        ):
            return {}
        return result
    except (ValueError, ValidationError):
        return {}


def signed(body, signature):
    secret = settings.WHATSAPP_APP_SECRET.get_secret_value()
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return bool(
        secret and signature.isascii() and hmac.compare_digest(expected, signature)
    )


def inbound(data, configured):
    if data.get("object") != "whatsapp_business_account":
        return
    for entry in data.get("entry", []):
        for change in entry.get("changes", []):
            field = change.get("field")
            if field not in ("messages", "smb_message_echoes"):
                continue
            value = change["value"]
            phone = value.get("metadata", {}).get("phone_number_id")
            if phone not in configured:
                continue
            number = configured[phone]
            if number.waba and entry.get("id") != number.waba:
                continue
            echo = field == "smb_message_echoes"
            for status in [] if echo else value.get("statuses", []):
                if status.get("status") == "failed":
                    yield {"failed": True, "bot": str(configured[phone].bot)}
            for msg in value.get("message_echoes" if echo else "messages", []):
                sender = msg.get("to" if echo else "from", "")
                own = re.sub(
                    "[^0-9]",
                    "",
                    number.display
                    or value.get("metadata", {}).get("display_phone_number", ""),
                )
                if (
                    sender == own
                    or msg.get("is_echo")
                    or (not echo and msg.get("to") and own and msg["to"] != own)
                ):
                    continue
                mid = msg.get("id")
                timestamp = str(msg.get("timestamp", ""))
                if not (
                    isinstance(mid, str)
                    and 0 < len(mid) <= 512
                    and re.fullmatch("[1-9][0-9]{7,14}", sender)
                    and re.fullmatch("[0-9]{10}", timestamp)
                ):
                    continue
                if int(timestamp) < number.linked_at:
                    continue
                if not -300 <= time.time() - int(timestamp) < 86400:
                    continue
                text = (
                    msg.get("text", {}).get("body", "")
                    if msg.get("type") == "text"
                    else ""
                )
                audio = msg.get("audio") or {}
                media = (
                    audio.get("id")
                    if isinstance(audio, dict)
                    and audio.get("voice") is True
                    and msg.get("type") == "audio"
                    and not echo
                    else None
                )
                if isinstance(text, str):
                    yield {
                        "phone": phone,
                        "bot": str(configured[phone].bot),
                        "sender": sender,
                        "text": text[:501],
                        **(
                            {"audio": media}
                            if isinstance(media, str)
                            and re.fullmatch("[0-9]{5,32}", media)
                            else {}
                        ),
                        "echo": echo,
                        "timestamp": int(timestamp),
                        "id": mid,
                    }


def digest(value):
    return hmac.new(
        settings.WHATSAPP_APP_SECRET.get_secret_value().encode(),
        value.encode(),
        hashlib.sha256,
    ).hexdigest()


def graph(phone):
    return f"https://graph.facebook.com/{settings.WHATSAPP_GRAPH_VERSION}/{phone}"


def headers(number):
    return {"Authorization": "Bearer " + number.token.get_secret_value()}


async def display_number(phone, number):
    async with httpx.AsyncClient(timeout=8) as client:
        response = await client.get(
            graph(phone),
            params={"fields": "display_phone_number"},
            headers=headers(number),
        )
        response.raise_for_status()
        return response.json()["display_phone_number"]


async def send(phone, number, sender, answer):
    async with httpx.AsyncClient(timeout=12) as client:
        response = await client.post(
            graph(phone) + "/messages",
            headers=headers(number),
            json={
                "messaging_product": "whatsapp",
                "to": sender,
                "type": "text",
                "text": {
                    "body": answer if len(answer) <= 4096 else answer[:4095] + "…",
                    "preview_url": False,
                },
            },
        )
        response.raise_for_status()
        if not response.json().get("messages"):
            raise ValueError("Missing message receipt")


READY = "folio:wa:ready"
# Atomically queue each Meta ID once. No raw contacts in keys or task arguments.
QUEUE = """
if redis.call('EXISTS',KEYS[1])==1 then return 0 end
if redis.call('EXISTS',KEYS[4])==1 then
 redis.call('SET',KEYS[1],1,'EX',172800)
 return 0
end
if redis.call('LLEN',KEYS[2])>=30 then return -1 end
redis.call('SET',KEYS[1],1,'EX',172800)
redis.call('RPUSH',KEYS[2],ARGV[1])
redis.call('EXPIRE',KEYS[2],1800)
redis.call('ZADD',KEYS[3],'NX',ARGV[2],ARGV[3])
return 1
"""


STOP = {
    "stop",
    "unsubscribe",
    "band karo",
    "روکیں",
    "بس",
    "رکیں",
    "stop reminders",
    "stop alerts",
    "opt out",
}


def opted_out(text):
    return text.casefold().strip(" .!؟?۔") in STOP


async def revoke(db, message):
    from sqlalchemy import select

    from app.models.bot import Bot
    from app.models.hosted import Appointment

    chat = "folio:wa:" + digest(
        f"{message['phone']}:{message['bot']}:{message['sender']}"
    )
    rows = await db.scalars(
        select(Appointment)
        .where(
            Appointment.bot_id
            == select(Bot.id)
            .where(Bot.public_id == UUID(message["bot"]))
            .scalar_subquery(),
            Appointment.care["chat"].astext == chat,
            Appointment.care["recipient"].astext.is_not(None),
        )
        .order_by(Appointment.id)
        .with_for_update()
    )
    for row in rows:
        if row.care["consent"] <= message["timestamp"]:
            row.care = {
                k: v for k, v in row.care.items() if k not in ("recipient", "consent")
            }
    await db.flush()


async def enqueue(redis, message):
    phone = message["phone"]
    chat = "folio:wa:" + digest(f"{phone}:{message['bot']}:{message['sender']}")
    key = "folio:wa:seen:" + digest(phone + ":" + message["id"])
    if not message.get("echo") and opted_out(message["text"]):
        await redis.eval(
            """if tonumber(redis.call('GET',KEYS[1]) or 0)<tonumber(ARGV[1]) then
        redis.call('SET',KEYS[1],ARGV[1],'EX',8640000) end""",
            1,
            chat + ":stop",
            message["timestamp"],
        )
    if message.get("echo"):
        # Never feed a staff message to the model. Deduplicate retransmissions.
        return await redis.eval(
            """
        if not redis.call('SET',KEYS[1],1,'NX','EX',172800) then return 0 end
        redis.call('SET',KEYS[2],1,'EX',1800)
        redis.call('DEL',KEYS[3])
        redis.call('LPUSH',KEYS[4],ARGV[1])
        redis.call('LTRIM',KEYS[4],0,19)
        redis.call('EXPIRE',KEYS[4],1800)
        return 1
        """,
            4,
            key,
            chat + ":staff",
            chat + ":state",
            "folio:wa:staff:" + message["bot"],
            json.dumps(
                dict(
                    contact=message["sender"][-4:],
                    body=message["text"] or "[Attachment]",
                    timestamp=message["timestamp"],
                )
            ),
        )
    return await redis.eval(
        QUEUE,
        4,
        key,
        chat + ":queue",
        READY,
        chat + ":staff",
        json.dumps(message),
        time.time(),
        chat,
    )


async def template(phone, number, sender, name, locale, label, code):
    async with httpx.AsyncClient(timeout=8) as client:
        response = await client.post(
            graph(phone) + "/messages",
            headers=headers(number),
            json={
                "messaging_product": "whatsapp",
                "to": sender,
                "type": "template",
                "template": {
                    "name": name,
                    "language": {"code": locale},
                    "components": [
                        {
                            "type": "body",
                            "parameters": [
                                {"type": "text", "text": s} for s in (label, code)
                            ],
                        }
                    ],
                },
            },
        )
        response.raise_for_status()
        return bool(response.json().get("messages"))
