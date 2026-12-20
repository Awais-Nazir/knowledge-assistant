import asyncio
import io
import json
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from docx import Document as WordDocument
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
from app.rag.chunker import DOCX_MIME_TYPE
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
            async with self.sessions() as db:
                yield db
                await db.commit()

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

    async def test_answer_content_counts_even_if_finalization_fails(self):
        async def partial(*args):
            async def events():
                yield {"type": "token", "content": "Part of the answer"}
                raise RuntimeError("Test interruption")

            return events()

        with patch("app.api.routers.chat.chat_service.chat", side_effect=partial):
            reply = await self.http.post("/api/v1/chat", json={"message": "Hours?"})
        self.assertIn('"type":"error"', reply.text)
        self.assertEqual(
            (await self.http.get("/api/v1/usage")).json()["messages"]["used"], 1
        )

    async def test_anonymous_demo_disabled_before_provider(self):
        with (
            patch.object(settings, "ENABLE_LIVE_PUBLIC_DEMO", False),
            patch("app.api.routers.public.get_llm") as provider,
        ):
            reply = await self.http.post("/api/v1/demo", json={"message": "Hours?"})
        self.assertEqual(reply.status_code, 404)
        provider.assert_not_called()

    async def test_uploaded_pdf_processed_once_and_returned_as_private_chat_source(
        self,
    ):
        await self.check_document_chat(
            "policy.pdf", FIXTURE_PDF.read_bytes(), "application/pdf"
        )

    async def test_word_and_text_uploads_process_and_cite_passages(self):
        doc = WordDocument()
        doc.add_paragraph("Library policy")
        doc.add_table(rows=1, cols=1).cell(0, 0).text = "Books are due Thursday."
        output = io.BytesIO()
        doc.save(output)
        await self.check_document_chat(
            "policy.DOCX", output.getvalue(), "application/octet-stream"
        )
        await self.check_document_chat(
            "policy.txt", b"Books are due Thursday.", "text/plain"
        )
        usage = (await self.http.get("/api/v1/usage")).json()
        self.assertEqual(usage["stored_pdf_pages"]["used"], 2)
        self.assertEqual(usage["uploads"]["used"], 2)

    async def test_document_formats_share_capacity_and_reject_invalid_files(self):
        async def upload(name, data, mime):
            return await self.http.post(
                "/api/v1/documents", files={"file": (name, data, mime)}
            )

        for name, data, mime, status in [
            ("notes.doc", b"legacy", "application/msword", 415),
            ("notes.docx", b"invalid package", DOCX_MIME_TYPE, 422),
            ("notes.txt", b"\x00data", "text/plain", 422),
            ("notes.txt", b"   ", "text/plain", 422),
        ]:
            with self.subTest(name=name):
                self.assertEqual((await upload(name, data, mime)).status_code, status)
        self.assertEqual(
            (
                await upload("policy.pdf", FIXTURE_PDF.read_bytes(), "application/pdf")
            ).status_code,
            201,
        )
        self.assertEqual(
            (await upload("large.txt", b"x" * 24001, "text/plain")).status_code, 422
        )
        self.assertEqual(
            (await upload("fits.txt", b"x" * 24000, "text/plain")).status_code, 201
        )
        usage = (await self.http.get("/api/v1/usage")).json()
        self.assertEqual(usage["stored_pdf_pages"]["used"], 10)
        self.assertEqual(usage["uploads"]["used"], 2)

    async def check_document_chat(self, name, content, mime):
        from app.workers.embedding_tasks import process_document

        upload = await self.http.post(
            "/api/v1/documents",
            files={"file": (name, content, mime)},
        )
        self.assertEqual(upload.status_code, 201)
        doc_id = upload.json()["id"]
        vector = [1.0] + [0.0] * 1535

        async def embed(texts):
            await asyncio.sleep(0.1)
            return [vector for _ in texts]

        embeddings = SimpleNamespace(
            embed=AsyncMock(side_effect=embed),
            embed_query=AsyncMock(return_value=vector),
            aclose=AsyncMock(),
        )
        with (
            patch.object(settings, "DATABASE_URL", TEST_DATABASE_URL),
            patch("app.rag.factory.create_embedder", return_value=embeddings),
        ):
            await asyncio.gather(
                *(asyncio.to_thread(process_document.run, doc_id) for _ in range(2))
            )
        embeddings.embed.assert_awaited_once()

        source_excerpts = []

        async def quote_source(prompt, **kwargs):
            source = json.loads(prompt)["sources"][0]
            source_excerpts.append(source["excerpt"])
            yield json.dumps(
                {
                    "status": "answered",
                    "answer": source["excerpt"] + " [Source 1]",
                    "evidence": [{"source": 1, "quote": source["excerpt"][:100]}],
                }
            )

        with (
            patch("app.rag.pipeline.get_embedder", return_value=embeddings),
            patch(
                "app.rag.pipeline.get_reranker",
                return_value=SimpleNamespace(
                    rerank=AsyncMock(return_value=[SimpleNamespace(index=0)])
                ),
            ),
            patch(
                "app.rag.pipeline.get_llm",
                return_value=SimpleNamespace(generate=quote_source),
            ),
        ):
            response = await self.http.post(
                "/api/v1/chat",
                json={"message": "What does the policy say?", "document_ids": [doc_id]},
            )
        events = [
            json.loads(line[6:])
            for line in response.text.splitlines()
            if line.startswith("data: ")
        ]
        self.assertEqual(events[-1]["type"], "done")
        citation = next(
            event["citations"][0] for event in events if event["type"] == "sources"
        )
        self.assertEqual(citation["document_id"], doc_id)
        if name.endswith(".pdf"):
            self.assertGreaterEqual(citation["page_number"], 1)
        else:
            self.assertIsNone(citation["page_number"])
            self.assertIn("Thursday", citation["content_preview"])
        self.assertEqual(citation["document_name"], name)
        self.assertTrue(citation["content_preview"].strip())
        self.assertEqual(len(source_excerpts), 1)
        self.assertEqual(citation["content_preview"], source_excerpts[0][:100])
        self.assertEqual(
            next(e["content"] for e in events if e["type"] == "token"),
            source_excerpts[0] + " [Source 1]",
        )

    async def test_redelivered_processing_job_does_not_repeat_provider_request(self):
        from uuid import UUID

        from app.models.document import Document, DocumentStatus
        from app.workers.embedding_tasks import process_document

        upload = await self.http.post(
            "/api/v1/documents",
            files={"file": ("policy.pdf", FIXTURE_PDF.read_bytes(), "application/pdf")},
        )
        self.assertEqual(upload.status_code, 201)
        document_id = UUID(upload.json()["id"])
        async with self.sessions.begin() as db:
            document = await db.get(Document, document_id)
            document.status = DocumentStatus.PROCESSING
        with (
            patch.object(settings, "DATABASE_URL", TEST_DATABASE_URL),
            patch("app.rag.factory.create_embedder") as provider,
        ):
            await asyncio.to_thread(process_document.run, str(document_id))
        provider.assert_not_called()
        async with self.sessions() as db:
            document = await db.get(Document, document_id)
            self.assertEqual(document.status, DocumentStatus.FAILED)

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
        from redis.asyncio import Redis

        async with Redis.from_url(settings.REDIS_URL) as redis:
            key = f"folio:ai:month:{datetime.now(UTC):%Y-%m}"
            await redis.set(key, 0, nx=True)
            await redis.set("folio:ai:budget-ready", key)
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
