import asyncio
import io
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from fastapi import Depends
from httpx import ASGITransport, AsyncClient
from pypdf import PdfReader, PdfWriter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.deps import get_current_active_user
from app.core.config import settings
from app.core.database import get_db
from app.core.exceptions import AppException
from app.main import app
from app.models import UsageEvent, User
from app.services.ai_usage import ai_usage_context, meter_openai
from app.services.usage_quota import daily_usage, next_midnight, reserve_daily_usage

TEST_DATABASE_URL = os.environ.get("FOLIO_TEST_DATABASE_URL")
TEST_REDIS_URL = os.environ.get("FOLIO_TEST_REDIS_URL")
FIXTURE_PDF = Path(__file__).with_name("fixtures") / "policy-pages.pdf"


@skipUnless(TEST_REDIS_URL, "Requires isolated test Redis")
class RedisAllowanceTests(IsolatedAsyncioTestCase):
    async def test_reading_a_meter_does_not_pin_an_unused_window(self):
        self.enterContext(patch.object(settings, "REDIS_URL", TEST_REDIS_URL))
        owner = uuid4()
        now = datetime.now(UTC)
        utc = await daily_usage(owner, "UTC", now=now)
        local = await daily_usage(owner, "Asia/Karachi", now=now)
        self.assertNotEqual(utc.resets_at, local.resets_at)
        self.assertEqual(local.resets_at, next_midnight(now, "Asia/Karachi"))

    async def test_atomic_message_limit_and_idempotent_refund(self):
        self.enterContext(patch.object(settings, "REDIS_URL", TEST_REDIS_URL))
        owner = uuid4()
        results = await asyncio.gather(
            *(
                reserve_daily_usage(owner, "Asia/Karachi", "messages", 50)
                for _ in range(55)
            ),
            return_exceptions=True,
        )
        denied = [item for item in results if isinstance(item, AppException)]
        self.assertEqual(
            [error.error_code for error in denied], ["DAILY_MESSAGE_LIMIT"] * 5
        )
        self.assertEqual((await daily_usage(owner, "Asia/Karachi")).messages, 50)

        reservation = next(item for item in results if not isinstance(item, Exception))
        await reservation.settle(refund=True)
        await reservation.settle(refund=True)
        self.assertEqual((await daily_usage(owner, "Asia/Karachi")).messages, 49)
        replacement = await reserve_daily_usage(owner, "Asia/Karachi", "messages", 50)
        self.assertEqual(await replacement.settle(), 1)
        self.assertEqual(await replacement.settle(), 0)

    async def test_timezone_change_and_late_refund_keep_windows_separate(self):
        self.enterContext(patch.object(settings, "REDIS_URL", TEST_REDIS_URL))
        reset = next_midnight(datetime.now(UTC), "Asia/Karachi")
        before = reset - timedelta(seconds=5)
        after = reset + timedelta(seconds=5)
        owner = uuid4()
        old = await reserve_daily_usage(
            owner, "Asia/Karachi", "messages", 50, now=before
        )
        pinned = await daily_usage(owner, "America/Los_Angeles", now=before)
        self.assertEqual((pinned.messages, pinned.resets_at), (1, reset))
        new = await reserve_daily_usage(
            owner, "America/Los_Angeles", "messages", 50, now=after
        )
        self.assertNotEqual(new.reset_at, old.reset_at)
        await old.settle(refund=True)
        self.assertEqual(
            (await daily_usage(owner, "America/Los_Angeles", now=after)).messages, 1
        )


@skipUnless(
    TEST_DATABASE_URL and TEST_REDIS_URL, "Requires isolated PostgreSQL and Redis"
)
class AllowanceApiTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        storage = self.enterContext(TemporaryDirectory())
        self.enterContext(
            patch.multiple(
                settings,
                REDIS_URL=TEST_REDIS_URL,
                LOCAL_UPLOAD_DIR=storage,
                SMTP_HOST="",
            )
        )
        engine = create_async_engine(TEST_DATABASE_URL)
        self.addAsyncCleanup(engine.dispose)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with self.sessions.begin() as db:
            owner = User(
                email=f"{uuid4()}@example.com",
                full_name="Test owner",
                time_zone="Asia/Karachi",
            )
            db.add(owner)
            await db.flush()
            self.owner = owner.id

        async def get_test_db():
            async with self.sessions.begin() as db:
                yield db

        async def get_test_owner(db: AsyncSession = Depends(get_db)):
            return await db.get(User, self.owner)

        for original, replacement in (
            (get_db, get_test_db),
            (get_current_active_user, get_test_owner),
        ):
            app.dependency_overrides[original] = replacement
            self.addCleanup(app.dependency_overrides.pop, original)
        self.http = await self.enterAsyncContext(
            AsyncClient(transport=ASGITransport(app=app), base_url="http://folio.test")
        )
        self.enterContext(patch("app.workers.embedding_tasks.process_document.delay"))

    async def test_chat_stream_completion_charges_and_failure_refunds(self):
        async def complete(*args):
            async def events():
                yield {"type": "token", "content": "Ready."}

            return events()

        async def fail(*args):
            async def events():
                raise RuntimeError("Synthetic provider failure")
                yield {}

            return events()

        with patch("app.api.routers.chat.chat_service.chat", side_effect=fail):
            reply = await self.http.post("/api/v1/chat", json={"message": "Hours?"})
            self.assertIn('"type":"error"', reply.text)
        self.assertEqual(
            (await self.http.get("/api/v1/usage")).json()["messages"]["used"], 0
        )

        with patch("app.api.routers.chat.chat_service.chat", side_effect=complete):
            reply = await self.http.post("/api/v1/chat", json={"message": "Hours?"})
            self.assertIn('"type":"done"', reply.text)
            long = await self.http.post("/api/v1/chat", json={"message": "x" * 501})
            self.assertEqual(long.status_code, 422)
        self.assertEqual(
            (await self.http.get("/api/v1/usage")).json()["messages"]["used"], 1
        )

    async def test_upload_rejects_scans_and_keeps_daily_count_after_deletion(self):
        blank = PdfWriter()
        blank.add_blank_page(width=72, height=72)
        output = io.BytesIO()
        blank.write(output)
        scan = await self.http.post(
            "/api/v1/documents",
            files={"file": ("scan.pdf", output.getvalue(), "application/pdf")},
        )
        self.assertEqual(scan.status_code, 422)
        for _ in range(3):
            uploaded = await self.http.post(
                "/api/v1/documents",
                files={
                    "file": ("guide.pdf", FIXTURE_PDF.read_bytes(), "application/pdf")
                },
            )
            self.assertEqual(uploaded.status_code, 201)
            removed = await self.http.delete(
                f"/api/v1/documents/{uploaded.json()['id']}"
            )
            self.assertEqual(removed.status_code, 200)
        extra = await self.http.post(
            "/api/v1/documents",
            files={"file": ("guide.pdf", FIXTURE_PDF.read_bytes(), "application/pdf")},
        )
        self.assertEqual(extra.status_code, 429)
        usage = (await self.http.get("/api/v1/usage")).json()
        self.assertEqual(usage["uploads"]["used"], 3)
        self.assertEqual(usage["stored_pdf_pages"]["used"], 0)

    async def test_simultaneous_pending_uploads_cannot_overbook_page_capacity(self):
        pdf = PdfReader(FIXTURE_PDF)
        writer = PdfWriter()
        for _ in range(7):
            writer.add_page(pdf.pages[0])
        output = io.BytesIO()
        writer.write(output)

        async def upload():
            return await self.http.post(
                "/api/v1/documents",
                files={"file": ("guide.pdf", output.getvalue(), "application/pdf")},
            )

        results = await asyncio.gather(upload(), upload())
        self.assertEqual(sorted(result.status_code for result in results), [201, 422])
        usage = (await self.http.get("/api/v1/usage")).json()
        self.assertEqual(usage["stored_pdf_pages"]["used"], 7)
        self.assertEqual(usage["uploads"]["used"], 1)

    async def test_actual_tokens_persist_and_unknown_usage_keeps_its_spend_reservation(
        self,
    ):
        with ai_usage_context(
            "test", self.owner, "Asia/Karachi", sessions=self.sessions
        ):
            async with meter_openai(
                "gpt-6-luna", "chat", ["test"], max_output=400
            ) as usage:
                usage.record(200, 20)
            with self.assertRaises(RuntimeError):
                async with meter_openai("gpt-6-luna", "chat", ["test"], max_output=400):
                    raise RuntimeError("Test provider refused stream")
            with patch.object(settings, "AI_MONTHLY_BUDGET_USD", Decimal("0.0002")):
                with self.assertRaises(AppException) as denied:
                    async with meter_openai(
                        "gpt-6-luna", "chat", ["test"], max_output=400
                    ):
                        self.fail("Provider would have run past the cap")
                self.assertEqual(denied.exception.error_code, "AI_MONTHLY_BUDGET")
        async with self.sessions() as db:
            events = (
                await db.scalars(
                    select(UsageEvent)
                    .where(UsageEvent.user_id == self.owner)
                    .order_by(UsageEvent.created_at)
                )
            ).all()
            self.assertEqual(
                [(e.input_tokens, e.output_tokens, e.outcome) for e in events],
                [(200, 20, "completed"), (None, None, "failed")],
            )
            self.assertEqual(events[0].cost_nanos, 30_000)
            self.assertGreater(events[1].cost_nanos, events[0].cost_nanos)
