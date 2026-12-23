"""Server-only Embedded Signup and resumable provisioning."""

import json
import re

import httpx
from cryptography.fernet import Fernet, InvalidToken
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.core.exceptions import AppException
from app.models.bot import WhatsAppLink
from app.services.whatsapp import Number, graph, numbers

ID = r"^[0-9]{5,32}$"


class Signup(BaseModel):
    nonce: str = Field(pattern=r"^[a-zA-Z0-9_-]{32,64}$")
    code: SecretStr = Field(min_length=1, max_length=4096)
    waba: str = Field(pattern=ID)
    phone: str | None = Field(default=None, pattern=ID)
    coexist: bool
    pin: SecretStr | None = None


def cipher():
    return Fernet(settings.WHATSAPP_TOKEN_KEY.get_secret_value().encode())


def options():
    try:
        cipher()
    except ValueError:
        return None
    if (
        re.fullmatch(ID, settings.WHATSAPP_APP_ID)
        and re.fullmatch(ID, settings.WHATSAPP_CONFIG_ID)
        and settings.WHATSAPP_APP_SECRET.get_secret_value()
        and settings.WHATSAPP_VERIFY_TOKEN.get_secret_value()
    ):
        return dict(
            appId=settings.WHATSAPP_APP_ID,
            configId=settings.WHATSAPP_CONFIG_ID,
            version=settings.WHATSAPP_GRAPH_VERSION,
        )


def credential(link):
    try:
        bot, waba, phone, token = json.loads(cipher().decrypt(link.ciphertext.encode()))
        if (bot, waba, phone) == (str(link.bot), link.waba, link.phone):
            return Number(bot=link.bot, token=token, waba=waba, display=link.display)
    except (ValueError, InvalidToken):
        pass
    raise AppException("Connection key unavailable. Contact support or reconnect.", 409)


def conflict(link):
    manual = numbers()
    return link.phone in manual or any(n.bot == link.bot for n in manual.values())


async def binding(db, bot):
    link = await db.get(WhatsAppLink, bot.public_id)
    if link:
        if conflict(link) or not link.ready:
            return None, None
        return link.phone, credential(link)
    return next(
        ((key, item) for key, item in numbers().items() if item.bot == bot.public_id),
        (None, None),
    )


async def call(method, path, token=None, **kwargs):
    # Never put codes, app secrets or tokens in request URLs or error strings.
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.request(
                method,
                graph(path),
                headers={"Authorization": "Bearer " + token} if token else {},
                **kwargs,
            )
            response.raise_for_status()
            data = response.json()
            if isinstance(data, dict) and "error" not in data:
                return data
    except (httpx.HTTPError, ValueError):
        pass
    raise AppException(
        "Meta could not complete setup. Refresh status, check access and try again.",
        502,
    )


async def connect(db, bot, data):
    old = await db.get(WhatsAppLink, bot.public_id)
    manual = numbers()
    if any(n.bot == bot.public_id for n in manual.values()) or (
        old and old.waba != data.waba
    ):
        raise AppException("Disconnect your existing account before switching.", 409)
    token = (
        await call(
            "POST",
            "oauth/access_token",
            data=dict(
                client_id=settings.WHATSAPP_APP_ID,
                client_secret=settings.WHATSAPP_APP_SECRET.get_secret_value(),
                code=data.code.get_secret_value(),
            ),
        )
    ).get("access_token")
    if not isinstance(token, str) or not token:
        raise AppException("Sign in with Meta again.", 422)
    # The grant must authorize the WABA and its actual phone edge.
    assets = await call(
        "GET",
        data.waba + "/phone_numbers",
        token,
        params={
            "fields": "id,display_phone_number,is_on_biz_app,platform_type,status",
            "limit": 100,
        },
    )
    matches = [
        x
        for x in assets.get("data", [])
        if x.get("id") == data.phone
        or (not data.phone and data.coexist and x.get("is_on_biz_app") is True)
    ]
    if len(matches) != 1 or (not data.phone and assets.get("paging", {}).get("next")):
        raise AppException("Select one verified number on the authorized account.", 422)
    asset = matches[0]
    phone = asset.get("id", "")
    if (
        not re.fullmatch(ID, phone)
        or not asset.get("display_phone_number")
        or asset.get("is_on_biz_app") is not data.coexist
        or (data.coexist and asset.get("platform_type") != "CLOUD_API")
    ):
        raise AppException(
            "Check your number and eligibility in Meta.",
            422,
        )
    if phone in manual or (old and (old.phone != phone or old.coexist != data.coexist)):
        raise AppException(
            "Number already managed or different from the linked number.", 409
        )
    link = old or WhatsAppLink(
        bot=bot.public_id, phone=phone, waba=data.waba, coexist=data.coexist
    )
    link.display = asset["display_phone_number"]
    link.ciphertext = (
        cipher()
        .encrypt(json.dumps([str(link.bot), link.waba, phone, token]).encode())
        .decode()
    )
    link.ready = False
    bot.whatsapp_phone_id = bot.whatsapp_revision = None
    db.add(link)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise AppException("Account or number already connected.", 409) from None
    try:
        await provision(
            link,
            token,
            data.pin,
            asset.get("platform_type") == "CLOUD_API"
            and asset.get("status") == "CONNECTED",
        )
    except AppException:
        # Keep successful one-time sync receipts, never activate partial setup.
        await db.commit()
        raise
    await db.commit()


async def provision(link, token, pin, registered):
    if not (await call("POST", link.waba + "/subscribed_apps", token)).get("success"):
        raise AppException("Check webhook permissions and reconnect.", 422)
    if link.coexist:
        for field, kind in (("contacts", "smb_app_state_sync"), ("history", "history")):
            if not getattr(link, field):
                result = await call(
                    "POST",
                    link.phone + "/smb_app_data",
                    token,
                    json=dict(messaging_product="whatsapp", sync_type=kind),
                )
                if not result.get("request_id"):
                    raise AppException(
                        "Sync unconfirmed. Check Meta before retrying.", 422
                    )
                setattr(link, field, result["request_id"])
    elif not registered:
        if not pin or not re.fullmatch("[0-9]{6}", pin.get_secret_value()):
            raise AppException("Reconnect with a six-digit registration PIN.", 422)
        if not (
            await call(
                "POST",
                link.phone + "/register",
                token,
                json=dict(messaging_product="whatsapp", pin=pin.get_secret_value()),
            )
        ).get("success"):
            raise AppException("Verify your registration PIN and reconnect.", 422)
    link.ready = True
