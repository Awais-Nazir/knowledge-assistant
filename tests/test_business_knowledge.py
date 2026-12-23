import os
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from fastapi import Depends
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.deps import get_current_active_user
from app.core.config import settings
from app.core.database import get_db
from app.main import app
from app.models import Bot, BotSource, BusinessProfile, Document, DocumentChunk
from app.models.document import DocumentStatus
from app.models.user import User
from app.storage.local import get_storage

DB = os.environ.get("FOLIO_TEST_DATABASE_URL")
REDIS = os.environ.get("FOLIO_TEST_REDIS_URL")


@skipUnless(DB and REDIS, "Requires isolated PostgreSQL and Redis")
class BusinessKnowledgeTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine(DB)
        self.addAsyncCleanup(engine.dispose)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        self.enterContext(
            patch.multiple(
                settings,
                REDIS_URL=REDIS,
                LOCAL_UPLOAD_DIR=self.enterContext(TemporaryDirectory()),
            )
        )
        self.queued = self.enterContext(
            patch("app.workers.embedding_tasks.process_document.delay")
        )
        async with self.sessions.begin() as db:
            first = User(
                email=f"{uuid4()}@example.com",
                full_name="Owner",
                time_zone="Asia/Karachi",
                clerk_user_id=f"user_{uuid4().hex}",
            )
            other = User(email=f"{uuid4()}@example.com", full_name="Other owner")
            db.add_all([first, other])
            await db.flush()
            self.owner, self.other = first.id, other.id
            self.bot = Bot(user_id=first.id)
            db.add_all([self.bot, Bot(user_id=other.id)])
            await db.flush()
            self.bot_id = self.bot.id
        self.actor = self.owner

        async def test_db():
            async with self.sessions() as db:
                yield db
                await db.commit()

        async def test_owner(db=Depends(get_db)):
            return await db.get(User, self.actor)

        app.dependency_overrides[get_db] = test_db
        app.dependency_overrides[get_current_active_user] = test_owner
        self.addCleanup(app.dependency_overrides.pop, get_db)
        self.addCleanup(app.dependency_overrides.pop, get_current_active_user)
        self.http = await self.enterAsyncContext(
            AsyncClient(transport=ASGITransport(app=app), base_url="http://folio.test")
        )

    async def create_faq(self, **overrides):
        return await self.http.post(
            "/api/v1/knowledge",
            json={
                "question": "When do applications close?",
                "answer": "Applications close on 30 September.",
                "kind": "faq",
                **overrides,
            },
        )

    async def ready_faq(self, source_id):
        from uuid import UUID

        async with self.sessions.begin() as db:
            source = await db.get(Document, UUID(source_id))
            source.status = DocumentStatus.READY
            db.add(
                DocumentChunk(
                    user_id=self.owner,
                    document_id=source.id,
                    chunk_index=0,
                    content="Applications close on 30 September.",
                    embedding=None,
                    metadata_={},
                )
            )

    async def test_profile_is_saved_normalized_and_scoped(self):
        payload = {
            "name": "  Horizon Admissions  ",
            "industry": "admissions",
            "languages": ["en", "ur", "en"],
            "phone": "0300 1234567",
            "website": "https://example.edu.pk",
            "time_zone": "Asia/Karachi",
        }
        response = await self.http.put("/api/v1/business", json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        state = response.json()
        self.assertEqual(state["profile"]["name"], "Horizon Admissions")
        self.assertEqual(state["profile"]["phone"], "+923001234567")
        self.assertEqual(state["profile"]["languages"], ["en", "ur"])
        self.assertTrue(state["setup"]["business_saved"])
        self.actor = self.other
        self.assertIsNone((await self.http.get("/api/v1/business")).json()["profile"])
        self.actor = self.owner
        payload["time_zone"] = "not/a-time-zone"
        self.assertEqual(
            (await self.http.put("/api/v1/business", json=payload)).status_code, 422
        )

    async def test_profile_description_categories_and_server_owned_timezone(self):
        response = await self.http.put(
            "/api/v1/business",
            json={
                "name": "Northstar Logistics",
                "industry": "logistics",
                "description": "  We deliver parcels for small businesses.  ",
                "time_zone": "Pacific/Honolulu",
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json()["profile"]["description"],
            "We deliver parcels for small businesses.",
        )
        self.assertEqual(response.json()["time_zone"], "Asia/Karachi")
        self.assertEqual(response.json()["profile"]["languages"], ["en"])
        updated = await self.http.put(
            "/api/v1/business",
            json={"name": "Northstar Delivery", "industry": "logistics"},
        )
        self.assertEqual(
            updated.json()["profile"]["description"],
            response.json()["profile"]["description"],
        )
        self.assertEqual(updated.json()["time_zone"], "Asia/Karachi")
        for description in ["x" * 1201, "bad\x00description"]:
            denied = await self.http.put(
                "/api/v1/business",
                json={
                    "name": "Northstar",
                    "industry": "logistics",
                    "description": description,
                },
            )
            self.assertEqual(denied.status_code, 422)

    async def test_new_faq_is_private_and_does_not_consume_file_uploads(self):
        for _ in range(4):
            response = await self.create_faq()
            self.assertEqual(response.status_code, 201, response.text)
            self.assertEqual(response.json()["source_kind"], "faq")
            self.assertEqual(response.json()["status"], "PENDING")
        self.assertEqual(self.queued.call_count, 4)
        usage = (await self.http.get("/api/v1/usage")).json()
        self.assertEqual(usage["uploads"]["used"], 0)
        self.assertEqual(usage["stored_pdf_pages"]["used"], 4)
        async with self.sessions() as db:
            self.assertIsNone(
                await db.scalar(
                    select(BotSource).where(BotSource.bot_id == self.bot_id)
                )
            )
        self.actor = self.other
        self.assertEqual((await self.http.get("/api/v1/knowledge")).json(), [])

    async def test_edit_revokes_publication_and_old_chunks(self):
        response = await self.create_faq()
        source_id = response.json()["id"]
        await self.ready_faq(source_id)
        from uuid import UUID

        async with self.sessions.begin() as db:
            bot = await db.get(Bot, self.bot_id)
            bot.is_enabled = True
            bot.hosted_link_enabled = True
            bot.widget_enabled = True
            db.add(
                BotSource(
                    bot_id=bot.id, user_id=self.owner, document_id=UUID(source_id)
                )
            )
            before_revision = bot.publication_revision
        source = (await self.http.get("/api/v1/knowledge")).json()[0]
        edit = {
            "question": source["question"],
            "answer": "Applications close on 15 October.",
            "kind": "correction",
            "revision": source["updated_at"],
        }
        blocked = await self.http.put("/api/v1/knowledge/" + source_id, json=edit)
        self.assertEqual(blocked.status_code, 409, blocked.text)
        edit["confirm_unpublish"] = True
        reply = await self.http.put("/api/v1/knowledge/" + source_id, json=edit)
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(reply.json()["status"], "PENDING")
        self.assertEqual(reply.json()["answer"], edit["answer"])
        async with self.sessions() as db:
            bot = await db.get(Bot, self.bot_id)
            self.assertFalse(bot.hosted_link_enabled)
            self.assertFalse(bot.widget_enabled)
            self.assertNotEqual(bot.publication_revision, before_revision)
            self.assertIsNone(
                await db.scalar(
                    select(DocumentChunk).where(
                        DocumentChunk.document_id == UUID(source_id)
                    )
                )
            )
            self.assertIsNone(
                await db.scalar(
                    select(BotSource).where(BotSource.document_id == UUID(source_id))
                )
            )
            doc = await db.get(Document, UUID(source_id))
            path = await get_storage().get_url(doc.storage_path)
            from pathlib import Path

            self.assertIn("15 October", Path(path).read_text())
        stale = await self.http.put("/api/v1/knowledge/" + source_id, json=edit)
        self.assertEqual(stale.status_code, 409)

    async def test_other_owner_cannot_edit_or_read_source(self):
        source_id = (await self.create_faq()).json()["id"]
        await self.ready_faq(source_id)
        source = (await self.http.get("/api/v1/knowledge")).json()[0]
        self.actor = self.other
        response = await self.http.put(
            "/api/v1/knowledge/" + source_id,
            json={
                "question": "Change another workspace?",
                "answer": "This must never be saved.",
                "revision": source["updated_at"],
            },
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(
            (
                await self.http.get("/api/v1/documents/" + source_id + "/passages")
            ).status_code,
            404,
        )

    async def test_setup_cannot_be_completed_without_real_test_and_publication(self):
        profile = {
            "name": "Horizon Admissions",
            "industry": "admissions",
            "languages": ["en"],
        }
        await self.http.put("/api/v1/business", json=profile)
        denied = await self.http.post("/api/v1/business/complete")
        self.assertEqual(denied.status_code, 422)
        source_id = (await self.create_faq()).json()["id"]
        await self.ready_faq(source_id)
        from uuid import UUID

        async with self.sessions.begin() as db:
            bot = await db.get(Bot, self.bot_id)
            db.add(
                BotSource(
                    bot_id=bot.id, user_id=self.owner, document_id=UUID(source_id)
                )
            )
            p = await db.get(BusinessProfile, self.owner)
            p.tested_revision = bot.publication_revision
        self.assertEqual(
            (await self.http.post("/api/v1/business/complete")).status_code, 422
        )
        async with self.sessions.begin() as db:
            bot = await db.get(Bot, self.bot_id)
            bot.is_enabled = True
            bot.hosted_link_enabled = True
        done = await self.http.post("/api/v1/business/complete")
        self.assertEqual(done.status_code, 200, done.text)
        self.assertIsNotNone(done.json()["setup"]["completed_at"])
        async with self.sessions.begin() as db:
            bot = await db.get(Bot, self.bot_id)
            bot.publication_revision = uuid4()
        self.assertFalse(
            (await self.http.get("/api/v1/business")).json()["setup"]["answer_tested"]
        )
