import asyncio
import logging
import re
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.exceptions import AppException
from app.models.usage import UsageEvent
from app.services.usage_quota import daily_usage

_NANOS_PER_DOLLAR = 1_000_000_000
_PRICES = {  # Standard uncached input and billed output, in nanodollars per token.
    "gpt-6-luna": (100, 500),
    "gpt-6-sol": (2_000, 10_000),
    "gpt-4o-mini": (150, 600),
    "text-embedding-3-small": (20, 0),
}

_RESERVE = """
if redis.call('EXISTS', KEYS[3]) ~= 0 then return 0 end
local ready = redis.call('GET', KEYS[4])
if not ready then return 3 end
if not string.match(ready, '^folio:ai:month:%d%d%d%d%-%d%d$') then return 3 end
-- A later month may start a new allowance, but a missing active counter is data loss.
if ready < KEYS[1] then
    redis.call('SET', KEYS[1], 0, 'NX', 'EXAT', ARGV[6])
    redis.call('SET', KEYS[4], KEYS[1])
end
local raw = redis.call('GET', KEYS[1])
local spend = tonumber(raw)
if not spend or spend < 0 then return 3 end
if spend + tonumber(ARGV[1]) > tonumber(ARGV[3]) then return 1 end
if ARGV[5] ~= '0' then
    local tokens = tonumber(redis.call('GET', KEYS[2])) or 0
    if tokens + tonumber(ARGV[2]) > tonumber(ARGV[4]) then return 2 end
    redis.call('INCRBY', KEYS[2], ARGV[2])
    redis.call('EXPIREAT', KEYS[2], ARGV[5])
end
redis.call('INCRBY', KEYS[1], ARGV[1])
redis.call('EXPIREAT', KEYS[1], ARGV[6])
redis.call('SET', KEYS[3], 'pending', 'EXAT', ARGV[6])
return 0
"""

_SETTLE = """
if redis.call('DEL', KEYS[3]) == 0 then return 0 end
if redis.call('EXISTS', KEYS[1]) == 1 then redis.call('INCRBY', KEYS[1], ARGV[1]) end
if redis.call('EXISTS', KEYS[2]) == 1 then redis.call('INCRBY', KEYS[2], ARGV[2]) end
return 1
"""

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class UsageContext:
    surface: str = "system"
    user_id: UUID | None = None
    time_zone: str = "UTC"
    sessions: async_sessionmaker[AsyncSession] = AsyncSessionLocal


_context = ContextVar("ai_usage_context", default=UsageContext())


@contextmanager
def ai_usage_context(
    surface: str,
    user_id: UUID | None = None,
    time_zone: str = "UTC",
    *,
    sessions: async_sessionmaker[AsyncSession] = AsyncSessionLocal,
) -> Iterator[None]:
    token = _context.set(UsageContext(surface, user_id, time_zone, sessions))
    try:
        yield
    finally:
        _context.reset(token)


@dataclass(slots=True)
class TokenCount:
    input_tokens: int | None = None
    output_tokens: int | None = None

    def record(self, input_tokens: int, output_tokens: int = 0) -> None:
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens


@asynccontextmanager
async def meter_openai(
    model: str, kind: str, inputs: Sequence[str], *, max_output: int = 0
) -> AsyncIterator[TokenCount]:
    context = _context.get()
    prices = next(
        (
            price
            for name, price in _PRICES.items()
            if model == name
            or re.fullmatch(rf"{re.escape(name)}-\d{{4}}-\d{{2}}-\d{{2}}", model)
        ),
        None,
    )
    if prices is None:
        raise AppException(
            "This AI model has no configured budget rate.", 503, "AI_MODEL_UNMETERED"
        )

    # UTF-8 bytes give a conservative allowance for the prompt. Include room
    # for provider chat framing, and retain the estimate on interrupted streams.
    input_estimate = sum(len(value.encode("utf-8")) for value in inputs) + 128
    token_estimate = input_estimate + max_output
    quoted_cost = input_estimate * prices[0] + max_output * prices[1]
    now = datetime.now(UTC)
    next_month = (now.replace(day=1) + timedelta(days=32)).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    )
    monthly_key = f"folio:ai:month:{now:%Y-%m}"
    daily_key, daily_expires = "folio:ai:no-account", 0
    if context.user_id is not None:
        today = await daily_usage(context.user_id, context.time_zone, pin=True, now=now)
        reset_epoch = int(today.resets_at.timestamp())
        daily_key = f"folio:ai:day:{context.user_id}:{reset_epoch}"
        daily_expires = reset_epoch + 86400

    event_id = uuid4()
    reservation_key = f"folio:ai:reservation:{event_id}"
    keys = (monthly_key, daily_key, reservation_key)
    try:
        async with Redis.from_url(settings.REDIS_URL) as redis:
            denied = await redis.eval(
                _RESERVE,
                len(keys) + 1,
                *keys,
                "folio:ai:budget-ready",
                quoted_cost,
                token_estimate,
                int(settings.AI_MONTHLY_BUDGET_USD * _NANOS_PER_DOLLAR),
                settings.AI_DAILY_ACCOUNT_TOKENS,
                daily_expires,
                int((next_month + timedelta(days=1)).timestamp()),
            )
    except RedisError:
        raise AppException(
            "Folio could not check AI usage. Please try again.",
            503,
            "AI_USAGE_UNAVAILABLE",
        ) from None
    if denied == 3:
        raise AppException(
            "AI answers are temporarily unavailable. Please try again later.",
            503,
            "AI_BUDGET_RECOVERY_REQUIRED",
        )
    if denied == 1:
        raise AppException(
            "Folio AI has reached its monthly budget.", 503, "AI_MONTHLY_BUDGET"
        )
    if denied == 2:
        raise AppException(
            "This workspace has reached its daily AI limit.", 429, "AI_DAILY_LIMIT"
        )

    tokens = TokenCount()
    outcome = "failed"
    try:
        yield tokens
        outcome = "completed"
    except (asyncio.CancelledError, GeneratorExit):
        outcome = "interrupted"
        raise
    finally:
        if tokens.input_tokens is None or tokens.output_tokens is None:
            cost, total = quoted_cost, token_estimate
        else:
            cost = tokens.input_tokens * prices[0] + tokens.output_tokens * prices[1]
            total = tokens.input_tokens + tokens.output_tokens
        await asyncio.shield(
            _finish_use(
                context,
                keys,
                event_id,
                model,
                kind,
                outcome,
                tokens,
                cost,
                cost - quoted_cost,
                total - token_estimate,
            )
        )


async def _finish_use(
    context: UsageContext,
    keys: tuple[str, str, str],
    event_id: UUID,
    model: str,
    kind: str,
    outcome: str,
    tokens: TokenCount,
    cost: int,
    cost_change: int,
    token_change: int,
) -> None:
    try:
        async with context.sessions.begin() as db:
            db.add(
                UsageEvent(
                    id=event_id,
                    user_id=context.user_id,
                    surface=context.surface,
                    provider="openai",
                    model=model,
                    kind=kind,
                    outcome=outcome,
                    input_tokens=tokens.input_tokens,
                    output_tokens=tokens.output_tokens,
                    cost_nanos=cost,
                )
            )
    except SQLAlchemyError:
        # Keep the reservation if its audit event could not be stored.
        logger.exception("Could not save the AI usage event")
        return
    try:
        async with Redis.from_url(settings.REDIS_URL) as redis:
            await redis.eval(_SETTLE, len(keys), *keys, cost_change, token_change)
    except RedisError:
        logger.warning("Could not reconcile a reserved AI cost")
