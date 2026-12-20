import logging
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Literal
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import settings
from app.core.exceptions import AppException

QuotaKind = Literal["messages", "uploads", "knowledge_edits"]

# The first request pins the current window. A timezone change can affect only
# the next window, even if several requests disagree about the owner's timezone.
_CHECK_QUOTA = """
local kind = ARGV[3]
local reset_at = tonumber(redis.call('HGET', KEYS[1], 'reset_at'))
if not reset_at or reset_at <= tonumber(ARGV[1]) then
    reset_at = tonumber(ARGV[2])
    if kind == '' then return {1, reset_at, 0, 0} end
    redis.call('DEL', KEYS[1])
    redis.call('HSET', KEYS[1], 'reset_at', reset_at)
    redis.call('EXPIREAT', KEYS[1], reset_at + 86400)
end
local messages = tonumber(redis.call('HGET', KEYS[1], 'messages')) or 0
local uploads = tonumber(redis.call('HGET', KEYS[1], 'uploads')) or 0
if kind == '' or kind == 'anchor' then return {1, reset_at, messages, uploads} end
local count = tonumber(redis.call('HGET', KEYS[1], kind)) or 0
if count >= tonumber(ARGV[4]) then return {0, reset_at, messages, uploads} end
redis.call('HSET', KEYS[1], 'reservation:' .. ARGV[5], kind)
redis.call('HINCRBY', KEYS[1], kind, 1)
return {1, reset_at, messages, uploads}
"""

_SETTLE_QUOTA = """
if tonumber(redis.call('HGET', KEYS[1], 'reset_at')) ~= tonumber(ARGV[1]) then
    return 0
end
local reservation = 'reservation:' .. ARGV[2]
local kind = redis.call('HGET', KEYS[1], reservation)
if not kind then return 0 end
redis.call('HDEL', KEYS[1], reservation)
if ARGV[3] == 'refund' then
    redis.call('HINCRBY', KEYS[1], kind, -1)
elseif kind == 'messages' then
    return redis.call('HINCRBY', KEYS[1], 'completed_messages', 1)
end
return 0
"""


def next_midnight(now: datetime, time_zone: str) -> datetime:
    zone = ZoneInfo(time_zone)
    tomorrow = now.astimezone(zone).date() + timedelta(days=1)
    return datetime.combine(tomorrow, time.min, zone).astimezone(UTC)


@dataclass(frozen=True, slots=True)
class DailyUsage:
    resets_at: datetime
    messages: int
    uploads: int


@dataclass(frozen=True, slots=True)
class QuotaReservation:
    key: str
    reset_at: int
    reservation_id: str

    async def settle(self, *, refund: bool = False) -> int:
        try:
            async with Redis.from_url(settings.REDIS_URL) as redis:
                return await redis.eval(
                    _SETTLE_QUOTA,
                    1,
                    self.key,
                    self.reset_at,
                    self.reservation_id,
                    "refund" if refund else "commit",
                )
        except RedisError:
            # Leave the counter charged if the settlement is unavailable.
            logging.getLogger(__name__).warning("Could not settle a daily allowance")
            return 0


async def _quota_window(
    user_id: UUID,
    time_zone: str,
    *,
    kind: str = "",
    limit: int = 0,
    reservation_id: str = "",
    now: datetime | None = None,
) -> tuple[int, int, int, int]:
    now = now or datetime.now(UTC)
    try:
        async with Redis.from_url(settings.REDIS_URL) as redis:
            allowed, reset, messages, uploads = await redis.eval(
                _CHECK_QUOTA,
                1,
                f"folio:daily:{user_id}",
                int(now.timestamp()),
                int(next_midnight(now, time_zone).timestamp()),
                kind,
                limit,
                reservation_id,
            )
    except RedisError:
        raise AppException(
            "Folio could not check your daily allowance. Please try again.",
            503,
            "USAGE_UNAVAILABLE",
        ) from None
    return allowed, reset, messages, uploads


async def daily_usage(
    user_id: UUID, time_zone: str, *, pin: bool = False, now: datetime | None = None
) -> DailyUsage:
    _, reset, messages, uploads = await _quota_window(
        user_id, time_zone, kind="anchor" if pin else "", now=now
    )
    return DailyUsage(datetime.fromtimestamp(reset, UTC), messages, uploads)


async def reserve_daily_usage(
    user_id: UUID,
    time_zone: str,
    kind: QuotaKind,
    limit: int,
    *,
    now: datetime | None = None,
) -> QuotaReservation:
    reservation_id = uuid4().hex
    allowed, reset, _, _ = await _quota_window(
        user_id,
        time_zone,
        kind=kind,
        limit=limit,
        reservation_id=reservation_id,
        now=now,
    )
    if not allowed:
        raise AppException(
            f"Daily {kind} allowance reached. Try again after your daily reset.",
            429,
            {
                "messages": "DAILY_MESSAGE_LIMIT",
                "uploads": "DAILY_UPLOAD_LIMIT",
                "knowledge_edits": "DAILY_KNOWLEDGE_LIMIT",
            }[kind],
            details={"resets_at": datetime.fromtimestamp(reset, UTC).isoformat()},
        )
    return QuotaReservation(f"folio:daily:{user_id}", reset, reservation_id)
