import asyncio
from datetime import UTC, datetime, timedelta
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import select

from app.core.exceptions import AppException
from app.models.billing import PaymentVerification, SubscriptionPeriod
from app.models.user import User
from app.services.billing_admin import verify_payment
from app.services.subscriptions import reserve_period_question, start_trial
from tests import test_business_knowledge as fixtures

DB, REDIS = fixtures.DB, fixtures.REDIS


@skipUnless(DB and REDIS, "Requires isolated PostgreSQL and Redis")
class SubscriptionTests(IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.BusinessKnowledgeTests.asyncSetUp

    async def trial(self, capacity=100):
        self.enterContext(
            patch("app.services.subscriptions.AsyncSessionLocal", self.sessions)
        )
        async with self.sessions.begin() as db:
            user = await db.get(User, self.owner)
            await start_trial(db, user)
            await db.flush()
            period = await db.scalar(
                select(SubscriptionPeriod).where(SubscriptionPeriod.user_id == user.id)
            )
            period.questions = capacity
            return period.id

    async def test_new_signup_gets_trial_without_migrating_existing_accounts(self):
        previous = (await self.http.get("/api/v1/billing")).json()
        self.assertEqual(previous["mode"], "legacy")
        result = await self.http.post(
            "/api/v1/auth/register",
            json={
                "email": f"{uuid4().hex}@example.com",
                "full_name": "New owner",
                "password": "LocalOnlyStrongPassword123!",
            },
        )
        self.assertEqual(result.status_code, 201, result.text)
        async with self.sessions() as db:
            user = await db.scalar(
                select(User).where(User.email == result.json()["email"])
            )
            self.assertTrue(user.billing_enabled)
            self.assertEqual(user.plan, "trial")
            period = await db.scalar(
                select(SubscriptionPeriod).where(SubscriptionPeriod.user_id == user.id)
            )
            self.assertEqual(period.questions, 100)
            self.assertEqual(period.ends_at - period.starts_at, timedelta(days=14))
        self.assertEqual(
            (await self.http.get("/api/v1/billing")).json()["mode"], "legacy"
        )

    async def test_concurrent_questions_cannot_overspend_and_refund_is_idempotent(self):
        period_id = await self.trial(2)
        results = await asyncio.gather(
            *[reserve_period_question(self.owner) for _ in range(5)],
            return_exceptions=True,
        )
        granted = [r for r in results if not isinstance(r, Exception)]
        denied = [r for r in results if isinstance(r, AppException)]
        self.assertEqual(len(granted), 2)
        self.assertEqual(len(denied), 3)
        self.assertTrue(
            all(r.error_code == "QUESTION_ALLOWANCE_EXHAUSTED" for r in denied)
        )
        await granted[0].settle(refund=True)
        await granted[0].settle(refund=True)
        await granted[1].settle()
        await granted[1].settle()
        async with self.sessions() as db:
            self.assertEqual((await db.get(SubscriptionPeriod, period_id)).used, 1)
        await reserve_period_question(self.owner)

    async def test_expiry_does_not_fall_back_to_free_daily_questions(self):
        await self.trial()
        with self.assertRaises(AppException) as error:
            await reserve_period_question(
                self.owner, now=datetime.now(UTC) + timedelta(days=15)
            )
        self.assertEqual(error.exception.error_code, "SUBSCRIPTION_EXPIRED")

    async def test_manual_receipt_amount_duplicate_renewal_and_prepaid(self):
        await self.trial()
        async with self.sessions.begin() as db:
            user = await db.get(User, self.owner)
            email = user.email

        async def grant(**changes):
            async with self.sessions.begin() as db:
                return await verify_payment(
                    db,
                    **{
                        "email": email,
                        "plan": "starter",
                        "amount": 3499,
                        "reference": str(uuid4()),
                        "operator": "local-test-verifier",
                        **changes,
                    },
                )

        with self.assertRaises(ValueError):
            await grant(amount=1)
        reference = str(uuid4())
        paid = await grant(reference=reference)
        self.assertEqual(paid.questions, 1000)
        with self.assertRaises(ValueError):
            await grant(reference=reference)
        renewal = await grant()
        self.assertEqual(renewal.starts_at, paid.ends_at)
        prepaid = await grant(plan=None, prepaid=10, amount=100)
        self.assertEqual(prepaid.id, paid.id)
        async with self.sessions.begin() as db:
            period = await db.get(SubscriptionPeriod, paid.id)
            period.used = period.questions
        reservation = await reserve_period_question(self.owner)
        await reservation.settle()
        async with self.sessions() as db:
            self.assertEqual(
                (await db.get(SubscriptionPeriod, paid.id)).prepaid_used, 1
            )
            audits = list(
                await db.scalars(
                    select(PaymentVerification).where(
                        PaymentVerification.user_id == self.owner
                    )
                )
            )
            self.assertEqual(len(audits), 3)
        with self.assertRaises(AppException):
            await reserve_period_question(
                self.owner, now=renewal.ends_at + timedelta(seconds=1)
            )
