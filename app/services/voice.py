"""Short WhatsApp Opus notes only. No local files or transcript cache."""

import asyncio
import base64
import hashlib
import logging
import re

import httpx

from app.core.config import settings
from app.core.plans import MAX_QUESTION_LENGTH
from app.services.whatsapp import graph, headers

LIMIT = 2 * 1024 * 1024


# HTTPX logs the complete URL at INFO, including signed media query strings.
def safe_request_log(record):
    return "lookaside.fbsbx.com" not in record.getMessage().lower()


logging.getLogger("httpx").addFilter(safe_request_log)


async def transcribe(message, number):
    if not settings.WHATSAPP_VOICE or not settings.OPENAI_API_KEY:
        return ""
    try:
        async with (
            asyncio.timeout(35),
            httpx.AsyncClient(
                timeout=15, trust_env=False, follow_redirects=False
            ) as client,
        ):
            return await read_note(client, message, number)
    except (
        TimeoutError,
        httpx.HTTPError,
        httpx.InvalidURL,
        KeyError,
        TypeError,
        ValueError,
        AttributeError,
    ):
        return ""


async def read_note(client, message, number):
    media = message["audio"]
    if not re.fullmatch("[0-9]{5,32}", media):
        return ""
    auth = headers(number)
    result = await client.get(
        graph(media), params={"phone_number_id": message["phone"]}, headers=auth
    )
    result.raise_for_status()
    meta = result.json()
    if not re.fullmatch(r"https://lookaside\.fbsbx\.com/[^\s\\]+", meta["url"]):
        return ""
    url = httpx.URL(meta["url"])
    size = int(meta["file_size"])
    if (
        str(meta["id"]) != media
        or not 0 < size <= LIMIT
        or meta["mime_type"].split(";")[0] != "audio/ogg"
        or url.scheme != "https"
        or url.host != "lookaside.fbsbx.com"
        or url.port is not None
        or url.userinfo
    ):
        return ""
    buf = bytearray()
    async with client.stream(
        "GET", url, headers={**auth, "Accept-Encoding": "identity"}
    ) as response:
        response.raise_for_status()
        if response.headers.get("content-encoding", "identity") != "identity":
            return ""
        async for chunk in response.aiter_bytes(65536):
            if len(buf) + len(chunk) > size:
                return ""
            buf.extend(chunk)
    digest = hashlib.sha256(buf)
    if (
        len(buf) != size
        or not buf.startswith(b"OggS")
        or b"OpusHead" not in buf[:80]
        or meta["sha256"]
        not in (digest.hexdigest(), base64.b64encode(digest.digest()).decode())
    ):
        return ""
    result = await client.post(
        "https://api.openai.com/v1/audio/transcriptions",
        headers={"Authorization": "Bearer " + settings.OPENAI_API_KEY},
        files={"file": ("note.ogg", bytes(buf), "audio/ogg")},
        data={
            "model": "gpt-4o-mini-transcribe",
            "include[]": "logprobs",
            "response_format": "json",
        },
    )
    result.raise_for_status()
    data = result.json()
    text = data["text"].strip()
    scores = [float(token["logprob"]) for token in data["logprobs"]]
    if (
        not scores
        or not -0.6 <= sum(scores) / len(scores) <= 0
        or min(scores) < -4
        or len(text) > MAX_QUESTION_LENGTH
        or not any(c.isalnum() for c in text)
    ):
        return ""
    return text
