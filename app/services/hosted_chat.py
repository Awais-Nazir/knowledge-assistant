import hashlib
import json
import secrets
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from redis.asyncio import Redis
from redis.exceptions import LockError, RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import AppException, AuthenticationError
from app.models.bot import Bot, BotSource
from app.models.document import Document, DocumentStatus
from app.models.hosted import PublicBotControl
from app.models.user import User
from app.rag.hosted_answer import DEFAULT_FALLBACK
from app.services.clerk_auth import verified_clerk_profile
from app.services.widget import chat_accent, widget_icon

VISITOR_RETENTION = timedelta(days=7)
SESSION_SECONDS = 30 * 60
DEFAULT_GREETING = "Hi! What can I help you find?"
DEFAULT_NAME = "Chat assistant"


def unavailable() -> AppException:
    return AppException("This chat link is unavailable.", 404, "HOSTED_UNAVAILABLE")


def session_expired() -> AppException:
    return AppException(
        "This chat session has ended. Start a new chat to continue.",
        409,
        "HOSTED_SESSION_EXPIRED",
    )


async def public_bots_paused(db: AsyncSession) -> bool:
    return (await db.scalar(select(PublicBotControl.paused))) is not False


async def ready_sources(db: AsyncSession, bot: Bot) -> list[uuid.UUID]:
    sources = await db.scalars(
        select(BotSource.document_id)
        .join(
            Document,
            (Document.id == BotSource.document_id)
            & (Document.user_id == BotSource.user_id),
        )
        .where(BotSource.bot_id == bot.id, Document.status == DocumentStatus.READY)
        .order_by(BotSource.document_id)
    )
    return list(sources)


async def verify_publisher(owner: User) -> str:
    if (
        settings.AUTH_PROVIDER != "clerk"
        or not owner.clerk_user_id
        or not owner.is_active
    ):
        raise AuthenticationError(
            "A verified Folio account is required to publish a chat."
        )
    _, verified_email = await verified_clerk_profile(owner.clerk_user_id)
    return verified_email


def public_profile(bot: Bot) -> dict[str, str]:
    return {
        "display_name": bot.display_name or DEFAULT_NAME,
        "subtitle": bot.colors.get("subtitle", ""),
        "greeting": bot.greeting or DEFAULT_GREETING,
        "fallback_message": bot.fallback_message or DEFAULT_FALLBACK,
        "hosted_accent": chat_accent(bot, "hosted_accent"),
        "icon": widget_icon(bot),
    }


@dataclass(frozen=True, slots=True)
class HostedTarget:
    bot: Bot
    owner: User
    sources: tuple[uuid.UUID, ...]
    preview: bool
    alert_email: str
    widget_origin: str | None = None

    @property
    def surface(self) -> str:
        if self.preview:
            return "hosted_preview"
        return "widget_chat" if self.widget_origin else "hosted_chat"

    def session_key(self, token: str) -> str:
        namespace = "preview" if self.preview else self.bot.hosted_slug
        if self.widget_origin:
            namespace = f"widget/{self.widget_origin}/{self.bot.widget_revision}"
        context = ":".join(
            [
                str(self.bot.id),
                str(namespace),
                str(self.bot.publication_revision),
                token,
            ]
            + [str(source) for source in self.sources]
        )
        return f"folio:hosted:session:{hashlib.sha256(context.encode()).hexdigest()}"


async def public_target(
    db: AsyncSession,
    identifier: str | uuid.UUID,
    *,
    verify: bool = True,
    widget_origin: str | None = None,
) -> HostedTarget:
    if await public_bots_paused(db):
        raise unavailable()
    widget = isinstance(identifier, uuid.UUID)
    identity = Bot.public_id == identifier if widget else Bot.hosted_slug == identifier
    enabled = Bot.widget_enabled if widget else Bot.hosted_link_enabled
    record = (
        await db.execute(
            select(Bot, User)
            .join(User, User.id == Bot.user_id)
            .where(
                identity,
                Bot.is_enabled.is_(True),
                enabled.is_(True),
                User.is_active.is_(True),
            )
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if record is None:
        raise unavailable()
    bot, owner = record
    if widget and (
        not bot.allowed_domain
        or (widget_origin and widget_origin != bot.allowed_domain)
    ):
        raise unavailable()
    sources = await ready_sources(db, bot)
    if not sources or not owner.clerk_user_id:
        raise unavailable()
    try:
        email = await verify_publisher(owner) if verify else owner.email
    except AuthenticationError:
        raise unavailable() from None
    return HostedTarget(
        bot, owner, tuple(sources), False, email, bot.allowed_domain if widget else None
    )


async def open_session(target: HostedTarget) -> str:
    token = secrets.token_urlsafe(32)
    try:
        async with Redis.from_url(settings.REDIS_URL) as redis:
            await redis.set(target.session_key(token), "[]", ex=SESSION_SECONDS)
    except RedisError:
        raise AppException("Could not open chat. Please try again.", 503) from None
    return token


@asynccontextmanager
async def session_history(key: str):
    try:
        async with Redis.from_url(settings.REDIS_URL) as redis:
            lock = redis.lock(f"{key}:lock", timeout=100, blocking=False)
            if not await lock.acquire():
                raise AppException("Wait for your previous question to finish.", 409)
            try:
                stored = await redis.getex(key, ex=SESSION_SECONDS)
                if stored is None:
                    raise session_expired()
                history = json.loads(stored)
                yield history
                await redis.set(
                    key, json.dumps(history[-4:]), ex=SESSION_SECONDS, xx=True
                )
            finally:
                try:
                    await lock.release()
                except LockError:
                    pass
    except RedisError:
        raise AppException(
            "Could not connect to chat. Please try again.", 503
        ) from None


def inbox_cutoff() -> datetime:
    return datetime.now(UTC) - VISITOR_RETENTION
