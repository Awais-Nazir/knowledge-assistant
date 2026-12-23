import uuid
from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, StringConstraints
from sqlalchemy import func, or_, update

from app.api.routers.hosted import Database, Owner, Question, chat_response, owner_bot
from app.core.config import settings
from app.core.exceptions import AppException
from app.core.rate_limit import rate_limit
from app.models.bot import Bot
from app.services.appointments import availability
from app.services.hosted_chat import (
    open_session,
    public_profile,
    public_target,
    ready_sources,
    require_publishing,
    unavailable,
    verify_publisher,
)
from app.services.widget import (
    WidgetAccent,
    WidgetIcon,
    chat_accent,
    website_origin,
    widget_icon,
    www_alias,
)

router = APIRouter(prefix="/hosted/widget", tags=["website chatbot"])
owner_router = APIRouter(prefix="/bot/widget", tags=["owner chatbot"])


class WidgetSettings(BaseModel):
    website: Annotated[str, StringConstraints(max_length=2048)]
    accent: WidgetAccent
    icon: WidgetIcon | None = None
    apply_to_chat: bool = False
    allow_www_alias: bool | None = None
    enabled: bool
    revision: uuid.UUID


class WidgetSite(BaseModel):
    origin: Annotated[str, StringConstraints(min_length=1, max_length=253)]


class WidgetQuestion(Question, WidgetSite):
    pass


def widget_settings(bot: Bot) -> dict:
    return {
        "public_id": bot.public_id,
        "origin": bot.allowed_domain,
        "allow_www_alias": bot.widget_allow_www,
        "accent": chat_accent(bot, "widget_accent"),
        "hosted_accent": chat_accent(bot, "hosted_accent"),
        "icon": widget_icon(bot),
        "enabled": bot.widget_enabled,
        "revision": bot.widget_revision,
        "last_seen_at": bot.widget_last_seen_at,
    }


@owner_router.get("")
async def read_widget_settings(db: Database, owner: Owner):
    return widget_settings(await owner_bot(db, owner))


@owner_router.put("")
async def save_widget_settings(data: WidgetSettings, db: Database, owner: Owner):
    origin = website_origin(data.website) if data.website.strip() else None
    if data.enabled:
        if not origin:
            raise AppException(
                "Enter your website address before enabling the bubble.", 422
            )
        await require_publishing(db)
        await verify_publisher(owner)
    bot = await owner_bot(db, owner, lock=True)
    if bot.widget_revision != data.revision:
        raise AppException("Widget settings changed. Refresh and try again.", 409)
    if data.enabled and not await ready_sources(db, bot):
        raise AppException(
            "Save at least one ready public source before enabling the bubble.", 422
        )
    alias_enabled = data.allow_www_alias
    if alias_enabled is None:
        alias_enabled = bot.widget_allow_www and bot.allowed_domain == origin
    if alias_enabled and not www_alias(origin):
        raise AppException(
            "Enter an HTTPS website address to allow its www version.", 422
        )
    if bot.allowed_domain != origin or bot.widget_allow_www != alias_enabled:
        bot.widget_last_seen_at = None
    bot.allowed_domain = origin
    bot.widget_allow_www = alias_enabled
    bot.widget_enabled = data.enabled
    if data.enabled:
        bot.is_enabled = True
    bot.colors = {
        **bot.colors,
        "widget_accent": data.accent,
        "widget_icon": data.icon or widget_icon(bot),
    }
    if data.apply_to_chat:
        bot.colors = {**bot.colors, "hosted_accent": data.accent}
    bot.widget_revision = uuid.uuid4()
    await db.commit()
    return widget_settings(bot)


@router.get("/{public_id}/frame")
async def widget_frame_config(public_id: uuid.UUID, request: Request, db: Database):
    # Folio's frontend also proxies this request, so many visitors can share an IP.
    client = request.client.host if request.client else "unknown"
    await rate_limit("folio:widget:frame", client, 600, 60)
    target = await public_target(db, public_id, verify=False)
    return {
        "origin": target.widget_origin,
        "alternate_origin": www_alias(target.bot.allowed_domain)
        if target.bot.widget_allow_www
        else None,
        "accent": chat_accent(target.bot, "widget_accent"),
        "icon": widget_icon(target.bot),
    }


def widget_client(request: Request) -> str:
    if request.headers.get("origin") not in settings.allowed_origins_list:
        raise unavailable()
    return request.client.host if request.client else "unknown"


@router.post("/{public_id}/check-in", status_code=204)
async def widget_check_in(
    public_id: uuid.UUID, data: WidgetSite, request: Request, db: Database
):
    client = widget_client(request)
    await rate_limit("folio:widget:installation", client, 120, 60)
    target = await public_target(db, public_id, verify=False, widget_origin=data.origin)
    await db.execute(
        update(Bot)
        .where(
            Bot.id == target.bot.id,
            Bot.widget_revision == target.bot.widget_revision,
            Bot.widget_enabled.is_(True),
            or_(
                Bot.widget_last_seen_at.is_(None),
                Bot.widget_last_seen_at < func.now() - timedelta(minutes=1),
            ),
        )
        .values(widget_last_seen_at=func.now())
    )
    await db.commit()
    return Response(status_code=204)


@router.post("/{public_id}/resolve")
async def resolve_widget(
    public_id: uuid.UUID, data: WidgetSite, request: Request, db: Database
):
    client = widget_client(request)
    await rate_limit("folio:hosted:resolve", client, 60, 60)
    target = await public_target(db, public_id, widget_origin=data.origin)
    return {
        "slots": await availability(db, target),
        **public_profile(target.bot, target.owner),
        "session": await open_session(target),
    }


@router.post("/{public_id}/chat")
async def widget_chat(
    public_id: uuid.UUID, data: WidgetQuestion, request: Request, db: Database
):
    client = widget_client(request)
    await rate_limit("folio:hosted:chat", client, 24, 60)
    await rate_limit("folio:hosted:bot-ip", f"{public_id}:{client}", 12, 60)
    target = await public_target(db, public_id, widget_origin=data.origin)
    return await chat_response(request, data, db, target)
