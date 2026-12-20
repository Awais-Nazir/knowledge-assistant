"""Meta Cloud API transport. Only operators can bind numbers to workspaces."""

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
            if change.get("field") != "messages":
                continue
            value = change["value"]
            phone = value.get("metadata", {}).get("phone_number_id")
            if phone not in configured:
                continue
            for status in value.get("statuses", []):
                if status.get("status") == "failed":
                    yield {"failed": True, "bot": str(configured[phone].bot)}
            for msg in value.get("messages", []):
                sender = msg.get("from", "")
                mid = msg.get("id")
                timestamp = str(msg.get("timestamp", ""))
                if not (
                    isinstance(mid, str)
                    and 0 < len(mid) <= 512
                    and re.fullmatch("[1-9][0-9]{7,14}", sender)
                    and re.fullmatch("[0-9]{10}", timestamp)
                ):
                    continue
                if not -300 <= time.time() - int(timestamp) < 86400:
                    continue
                text = (
                    msg.get("text", {}).get("body", "")
                    if msg.get("type") == "text"
                    else ""
                )
                if isinstance(text, str):
                    yield {
                        "phone": phone,
                        "bot": str(configured[phone].bot),
                        "sender": sender,
                        "text": text[:501],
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
if redis.call('LLEN',KEYS[2])>=30 then return -1 end
redis.call('SET',KEYS[1],1,'EX',172800)
redis.call('RPUSH',KEYS[2],ARGV[1])
redis.call('EXPIRE',KEYS[2],1800)
redis.call('ZADD',KEYS[3],'NX',ARGV[2],ARGV[3])
return 1
"""


async def enqueue(redis, message):
    phone = message["phone"]
    chat = "folio:wa:" + digest(f"{phone}:{message['bot']}:{message['sender']}")
    key = "folio:wa:seen:" + digest(phone + ":" + message["id"])
    return await redis.eval(
        QUEUE, 3, key, chat + ":queue", READY, json.dumps(message), time.time(), chat
    )
