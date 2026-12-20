import os
import unittest
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from redis.asyncio import Redis

from app.services.ai_usage import _RESERVE
from app.services.budget_recovery import RESTORE, minimum_nanos

REDIS_URL = os.environ.get("FOLIO_TEST_REDIS_URL")


@unittest.skipUnless(REDIS_URL, "Requires isolated test Redis")
class BudgetRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.redis = Redis.from_url(REDIS_URL)
        self.addAsyncCleanup(self.redis.aclose)
        self.month = "folio:ai:month:2098-01"
        self.next = "folio:ai:month:2098-02"
        tag = str(uuid4())
        self.day = f"test:budget:day:{tag}"
        self.reservation = f"test:budget:reservation:{tag}"
        self.ready = f"test:budget:ready:{tag}"
        self.expiry = int((datetime.now(UTC) + timedelta(days=1)).timestamp())
        await self.redis.delete(self.month, self.next)

        async def cleanup():
            await self.redis.delete(
                self.month, self.next, self.day, self.reservation, self.ready
            )

        self.addAsyncCleanup(cleanup)

    async def reserve(self, month=None):
        return await self.redis.eval(
            _RESERVE,
            4,
            month or self.month,
            self.day,
            self.reservation,
            self.ready,
            20,
            10,
            100,
            1000,
            self.expiry,
            self.expiry,
        )

    async def test_missing_marker_never_permits_a_paid_call(self):
        self.assertEqual(await self.reserve(), 3)
        self.assertIsNone(await self.redis.get(self.reservation))
        self.assertIsNone(await self.redis.get(self.month))

    async def test_missing_active_month_requires_recovery(self):
        await self.redis.set(self.ready, self.month)
        self.assertEqual(await self.reserve(), 3)
        self.assertIsNone(await self.redis.get(self.day))

    async def test_corrupt_counter_is_not_treated_as_zero(self):
        await self.redis.set(self.ready, self.month)
        await self.redis.set(self.month, "broken")
        self.assertEqual(await self.reserve(), 3)

    async def test_healthy_state_preserves_the_cap(self):
        await self.redis.set(self.ready, self.month)
        await self.redis.set(self.month, 90)
        self.assertEqual(await self.reserve(), 1)
        self.assertEqual(await self.redis.get(self.month), b"90")

    async def test_month_rollover_starts_the_new_month_only(self):
        await self.redis.set(self.ready, self.month)
        await self.redis.set(self.month, 95)
        self.assertEqual(await self.reserve(self.next), 0)
        self.assertEqual(await self.redis.get(self.month), b"95")
        self.assertEqual(await self.redis.get(self.next), b"20")
        self.assertEqual(await self.redis.get(self.ready), self.next.encode())

    async def test_restore_never_lowers_existing_reservations(self):
        await self.redis.set(self.month, 80)
        floor = await self.redis.eval(
            RESTORE, 2, self.month, self.ready, 30, self.expiry
        )
        self.assertEqual(floor, 80)
        self.assertEqual(await self.redis.get(self.ready), self.month.encode())
        self.assertGreater(await self.redis.ttl(self.month), 0)

    async def test_full_cap_restore_blocks_new_spending(self):
        await self.redis.eval(RESTORE, 2, self.month, self.ready, 100, self.expiry)
        self.assertEqual(await self.reserve(), 1)

    async def test_reconciled_restore_resumes_without_resetting_usage(self):
        await self.redis.eval(RESTORE, 2, self.month, self.ready, 30, self.expiry)
        self.assertEqual(await self.reserve(), 0)
        self.assertEqual(await self.redis.get(self.month), b"50")


class RecoveryAmountTests(unittest.TestCase):
    def test_fractional_nanodollars_round_up(self):
        self.assertEqual(minimum_nanos("0.0000000001"), 1)
