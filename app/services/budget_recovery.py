"""Conservatively restore AI spending state while paid writers are stopped.

Dry-run by default. An unreconciled recovery reserves the full monthly cap.
Never prints credentials and never lowers an existing spending counter.
"""

import argparse
import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from redis.asyncio import Redis
from sqlalchemy import func, select

from app.core.config import settings
from app.core.database import AsyncSessionLocal, engine
from app.models.usage import UsageEvent

READY_KEY = "folio:ai:budget-ready"
NANOS = 1_000_000_000

RESTORE = """
local raw = redis.call('GET', KEYS[1])
local current = tonumber(raw or '0')
if not current or current < 0 then
    return redis.error_reply('Invalid spending counter')
end
local floor = math.max(current, tonumber(ARGV[1]))
redis.call('SET', KEYS[1], floor, 'EXAT', ARGV[2])
redis.call('SET', KEYS[2], KEYS[1])
return floor
"""


def minimum_nanos(value: str) -> int:
    amount = Decimal(value)
    if not amount.is_finite() or amount < 0:
        raise argparse.ArgumentTypeError("Use a finite, non-negative USD amount.")
    return int((amount * NANOS).to_integral_value(rounding="ROUND_CEILING"))


async def recover(args: argparse.Namespace) -> None:
    now = datetime.now(UTC)
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = (start + timedelta(days=32)).replace(day=1)
    key = f"folio:ai:month:{now:%Y-%m}"
    async with AsyncSessionLocal() as db:
        recorded = int(
            await db.scalar(
                select(func.coalesce(func.sum(UsageEvent.cost_nanos), 0)).where(
                    UsageEvent.created_at >= start, UsageEvent.created_at < end
                )
            )
        )
    async with Redis.from_url(settings.REDIS_URL) as redis:
        raw = await redis.get(key)
        current = int(raw) if raw is not None else 0
        if current < 0:
            raise ValueError("Invalid spending counter; investigate before recovery.")
        # Settled records cannot reconstruct uncertain in-flight requests.
        floor = max(recorded, current, args.minimum_usd)
        if not args.usage_reconciled:
            floor = max(floor, int(settings.AI_MONTHLY_BUDGET_USD * NANOS))
        result = {
            "month": f"{now:%Y-%m}",
            "recorded_nanos": recorded,
            "existing_nanos": current,
            "restored_floor_nanos": floor,
            "applied": args.apply,
            "usage_reconciled": args.usage_reconciled,
        }
        if args.apply:
            result["restored_floor_nanos"] = await redis.eval(
                RESTORE,
                2,
                key,
                READY_KEY,
                floor,
                int((end + timedelta(days=1)).timestamp()),
            )
        print(json.dumps(result))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--writers-paused", action="store_true")
    parser.add_argument("--usage-reconciled", action="store_true")
    parser.add_argument(
        "--minimum-usd",
        type=minimum_nanos,
        default=0,
        help="Conservative total including uncertain provider usage.",
    )
    args = parser.parse_args()
    if args.apply and not args.writers_paused:
        parser.error("--apply requires --writers-paused; stop API and worker first.")

    async def run():
        try:
            await recover(args)
        finally:
            await engine.dispose()

    asyncio.run(run())


if __name__ == "__main__":
    main()
