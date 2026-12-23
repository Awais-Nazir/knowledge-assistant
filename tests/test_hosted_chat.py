import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import patch
from uuid import UUID, uuid4

from fastapi import Depends, Request
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.deps import get_current_user
from app.core.config import settings
from app.core.database import get_db
from app.core.exceptions import AppException, AuthenticationError
from app.main import app
from app.models import (
    Bot,
    Document,
    DocumentStatus,
    PublicBotAudit,
    User,
    VisitorQuestion,
)
from app.models.hosted import PublicBotControl
from app.rag.hybrid_retriever import RetrievedChunk
from app.services.hosted_chat import publisher_verification_key
from app.services.usage_quota import reserve_daily_usage
from app.services.widget import website_origin

TEST_DB = os.environ.get("FOLIO_TEST_DATABASE_URL")
TEST_REDIS = os.environ.get("FOLIO_TEST_REDIS_URL")


def stream_events(response):
    return [
        json.loads(line.removeprefix("data: "))
        for line in response.text.splitlines()
        if line.startswith("data: ")
    ]


class WebsiteOriginTests(IsolatedAsyncioTestCase):
    def test_normalizes_the_visible_site_and_rejects_invalid_origins(self):
        with patch.object(settings, "APP_ENV", "production"):
            self.assertEqual(
                website_origin("www.Clinic.example/appointments"),
                "https://www.clinic.example",
            )
            self.assertEqual(
                website_origin("HTTPS://Bücher.example:443"),
                "https://xn--bcher-kva.example",
            )
            for value in (
                "http://clinic.example",
                "https://www.clinic.example:8443",
                "https://clinic.example@other.example",
                "https://example.org\\@other.example",
                "https://*.clinic.example",
                "https://clinic.example;frame-src",
                "https://127.0.0.1",
                "https://0x7f.0.0.0x01",
            ):
                with self.subTest(value=value), self.assertRaises(AppException):
                    website_origin(value)
        with patch.object(settings, "APP_ENV", "development"):
            self.assertEqual(
                website_origin("http://127.0.0.1:3310/demo"), "http://127.0.0.1:3310"
            )


@skipUnless(TEST_DB and TEST_REDIS, "Requires isolated PostgreSQL and Redis")
class HostedChatTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(
            patch.multiple(
                settings, AUTH_PROVIDER="clerk", REDIS_URL=TEST_REDIS, SMTP_HOST=""
            )
        )
        engine = create_async_engine(TEST_DB)
        self.addAsyncCleanup(engine.dispose)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        self.owner, self.other, self.admin = (uuid4() for _ in range(3))
        async with self.sessions.begin() as db:
            for user_id in (self.owner, self.other, self.admin):
                db.add(
                    User(
                        id=user_id,
                        clerk_user_id=f"user_{user_id}",
                        email=f"{user_id}@example.com",
                        full_name="Test",
                        role="admin" if user_id == self.admin else "user",
                    )
                )
            await db.flush()
            public = self.document(self.owner)
            private = self.document(self.owner)
            other = self.document(self.other)
            unready = self.document(self.owner, status=DocumentStatus.PENDING)
            bot = Bot(user_id=self.owner)
            db.add_all([bot, Bot(user_id=self.other), public, private, other, unready])
            await db.flush()
            self.bot, self.public, self.private, self.unready, self.foreign = (
                bot.id,
                public.id,
                private.id,
                unready.id,
                other.id,
            )
        self.addAsyncCleanup(self.remove_fixtures)

        async def test_session():
            async with self.sessions.begin() as db:
                yield db

        async def test_user(request: Request, db: AsyncSession = Depends(get_db)):
            user_id = {"other": self.other, "admin": self.admin}.get(
                request.headers.get("test-role"), self.owner
            )
            return await db.get(User, user_id)

        for original, replacement in (
            (get_db, test_session),
            (get_current_user, test_user),
        ):
            app.dependency_overrides[original] = replacement
            self.addCleanup(app.dependency_overrides.pop, original)
        self.http = await self.enterAsyncContext(
            AsyncClient(
                transport=ASGITransport(app=app, client=(f"test-{uuid4()}", 12345)),
                base_url="http://folio.test",
            )
        )
        self.publisher_profile = self.enterContext(
            patch(
                "app.services.hosted_chat.verified_clerk_profile",
                return_value=(None, "verified@example.com"),
            )
        )

        async def rank(_db, _question, scope):
            self.assertEqual((scope.user_id, scope.bot_id), (self.owner, self.bot))
            return [
                RetrievedChunk(
                    uuid4(),
                    self.public,
                    "The clinic opens at 9 AM.",
                    {"original_name": "Public FAQ", "page_number": 1},
                    1.0,
                )
            ]

        async def generate(**kwargs):
            yield json.dumps(
                {
                    "status": "answered",
                    "answer": "It opens at 9 AM. [Source 1]",
                    "evidence": [{"source": 1, "quote": "The clinic opens at 9 AM."}],
                }
            )

        self.rank = self.enterContext(
            patch("app.api.routers.hosted.rank_chunks", side_effect=rank)
        )
        self.model = self.enterContext(patch("app.rag.hosted_answer.get_llm"))
        self.model.return_value.generate.side_effect = generate

    @staticmethod
    def document(owner, status=DocumentStatus.READY):
        return Document(
            user_id=owner,
            filename="test.pdf",
            original_name="FAQ.pdf",
            mime_type="application/pdf",
            file_size=1,
            storage_path="test",
            status=status,
        )

    async def remove_fixtures(self):
        async with self.sessions.begin() as db:
            control = await db.get(PublicBotControl, 1)
            control.paused = False
            await db.execute(
                delete(PublicBotAudit).where(PublicBotAudit.actor_id == self.admin)
            )
            await db.execute(
                delete(User).where(User.id.in_((self.owner, self.other, self.admin)))
            )

    async def settings(self, sources: list, *, confirmed: bool = True):
        bot = (await self.http.get("/api/v1/bot")).json()
        return await self.http.put(
            "/api/v1/bot",
            json={
                "display_name": "Test clinic",
                "greeting": "Welcome!",
                "fallback_message": "Call reception.",
                "revision": bot["revision"],
                "source_ids": [str(source) for source in sources],
                "confirm_public": confirmed,
            },
        )

    async def publish(self) -> str:
        saved = await self.settings([self.public])
        self.assertEqual(saved.status_code, 200, saved.text)
        published = await self.http.put(
            "/api/v1/bot/hosted-link", json={"enabled": True}
        )
        self.assertEqual(published.status_code, 200, published.text)
        return published.json()["hosted_slug"]

    async def test_public_control_cannot_be_removed(self):
        from sqlalchemy import text
        from sqlalchemy.exc import IntegrityError

        async with self.sessions.begin() as db:
            for statement in (
                "DELETE FROM public_bot_control",
                "TRUNCATE public_bot_control",
            ):
                with self.assertRaises(IntegrityError):
                    async with db.begin_nested():
                        await db.execute(text(statement))
            self.assertFalse((await db.get(PublicBotControl, 1)).paused)

    async def test_private_draft_and_version_checks(self):
        await self.publish()
        path = "/api/v1/bot"
        current = (await self.http.get(path)).json()
        base = {"revision": current["revision"]}
        for invalid in (self.foreign, self.unready):
            r = await self.http.put(
                path + "/draft", json={**base, "source_ids": [str(invalid)]}
            )
            self.assertEqual(r.status_code, 409, r.text)
        r = await self.http.put(
            path + "/draft", json={**base, "source_ids": [str(self.private)]}
        )
        self.assertEqual(r.status_code, 200, r.text)
        version = {**base, "draft_id": r.json()["draft"]["id"]}
        self.assertEqual(r.json()["source_ids"], [str(self.public)])
        self.assertEqual(
            (await self.http.post(path + "/draft/apply", json=version)).status_code, 422
        )
        result = await self.http.post(path + "/preview", json=version)
        self.rank.side_effect = None
        self.rank.return_value = [
            RetrievedChunk(uuid4(), self.private, "The clinic opens at 9 AM.", {}, 1.0)
        ]
        reply = await self.http.post(
            path + "/preview/chat",
            json={
                **version,
                "session": result.json()["session"],
                "message": "When do you open?",
            },
        )
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(self.rank.call_args.args[2].document_ids, (self.private,))
        self.assertEqual(
            (await self.http.get(path)).json()["source_ids"], [str(self.public)]
        )
        applied = await self.http.post(path + "/draft/apply", json=version)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json()["source_ids"], [str(self.private)])
        self.assertEqual(
            (await self.http.post(path + "/draft/apply", json=version)).status_code, 409
        )

    async def test_old_inquiry_stays_searchable(self):
        from datetime import UTC, datetime, timedelta

        from app.models.hosted import VisitorLead

        now = datetime.now(UTC)
        async with self.sessions.begin() as db:
            for i in range(106):
                db.add(
                    VisitorLead(
                        bot_id=self.bot,
                        session_hash=str(i),
                        name="Visitor " + str(i),
                        consented_at=now,
                        created_at=now - timedelta(minutes=i),
                        needs_follow_up=i >= 100,
                        expires_at=now + timedelta(days=1)
                        if i != 105
                        else now - timedelta(seconds=1),
                    )
                )
        url = "/api/v1/bot/inbox"
        result = (await self.http.get(url + "?status=pending")).json()
        self.assertEqual(
            (result["total"], result["pending"], len(result["items"])), (105, 5, 5)
        )
        self.assertEqual(
            (await self.http.get(url + "?q=visitor%20104")).json()["matched"], 1
        )
        self.assertEqual(
            (await self.http.get(url + "?offset=100")).json()["matched"], 105
        )

        key = result["items"][0]["id"]
        action = "/api/v1/bot/leads/" + key + "/follow-up"
        details = {
            "owner_note": "Confidential",
            "needs_follow_up": True,
            "stage": "waiting",
        }
        invalid = await self.http.put(
            action, json={**details, "remind_at": (now + timedelta(days=2)).isoformat()}
        )
        self.assertEqual(invalid.status_code, 422)
        valid = await self.http.put(
            action,
            json={**details, "remind_at": (now + timedelta(hours=2)).isoformat()},
        )
        self.assertEqual(valid.status_code, 200, valid.text)
        self.assertEqual(
            (await self.http.get(url + "?status=waiting")).json()["matched"], 1
        )
        csv = "/api/v1/bot/inquiries.csv?scope="
        export = await self.http.get(csv + "leads&ids=" + key)
        self.assertIn("Visitor 100", export.text)
        self.assertNotIn("Visitor 101", export.text)
        self.assertNotIn("Confidential", export.text)
        self.assertNotIn("Visitor 100", (await self.http.get(csv + "questions")).text)

    async def test_pause_all_sources(self):
        await self.publish()
        path = "/api/v1/bot"
        rev = (await self.http.get(path)).json()["revision"]
        data = {"revision": rev, "confirm_pause": False}
        self.assertEqual(
            (await self.http.post(path + "/draft/pause", json=data)).status_code, 422
        )
        data["confirm_pause"] = True
        result = await self.http.post(path + "/draft/pause", json=data)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["source_ids"], [])
        self.assertFalse(result.json()["enabled"])
        self.assertIn(str(self.public), result.json()["history"][0]["sources"])
        self.assertEqual(
            (await self.http.post(path + "/draft/pause", json=data)).status_code, 409
        )

    async def test_bulk_categories_and_live_deletion(self):
        await self.publish()
        url = "/api/v1/documents/"
        current = (await self.http.get("/api/v1/bot")).json()
        draft = (
            await self.http.put(
                "/api/v1/bot/draft",
                json={
                    "revision": current["revision"],
                    "source_ids": [str(self.private)],
                },
            )
        ).json()["draft"]
        denied = await self.http.put(
            url + "category", json={"ids": [str(self.foreign)], "category": "Fees"}
        )
        self.assertEqual(denied.status_code, 409)
        result = await self.http.put(
            url + "category",
            json={"ids": [str(self.public), str(self.private)], "category": "Fees"},
        )
        self.assertEqual(result.json(), {"updated": 2})
        preview = await self.http.post(
            "/api/v1/bot/preview", json={"draft_id": draft["id"]}
        )
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(
            (await self.http.delete(url + str(self.public))).status_code, 409
        )

    async def test_owner_booking_changes(self):
        path = "/api/v1/bot/appointments"
        start = datetime.now(UTC) + timedelta(days=1)
        result = await self.http.post(
            path, json={"starts_at": start.isoformat(), "count": 2, "weeks": 3}
        )
        self.assertEqual(result.json(), {"added": 6})
        slots = (await self.http.get(path)).json()
        from uuid import UUID

        from app.models.hosted import Appointment

        async with self.sessions.begin() as db:
            slot = await db.get(Appointment, UUID(slots[0]["id"]))
            slot.email = "owner@example.com"
            slot.session_key = "booking-" + str(uuid4())
            slot.owner_note = "Private note"
        url = path + "/" + slots[0]["id"]
        change = {"expected": start.isoformat(), "move_to": slots[1]["starts_at"]}
        self.assertEqual((await self.http.patch(url, json=change)).status_code, 409)
        change["move_to"] = (start + timedelta(days=2)).isoformat()
        self.assertEqual((await self.http.patch(url, json=change)).status_code, 200)
        self.assertEqual((await self.http.patch(url, json=change)).status_code, 409)
        res = await self.http.patch(
            url,
            json={
                "expected": change["move_to"],
                "outcome": "cancelled",
                "cancellation_reason": "Unavailable",
            },
        )
        self.assertEqual(res.status_code, 200, res.text)

        reopened = {"starts_at": change["move_to"], "count": 1}
        self.assertEqual((await self.http.post(path, json=reopened)).status_code, 201)
        self.assertEqual((await self.http.post(path, json=reopened)).status_code, 409)
        async with self.sessions.begin() as db:
            old = await db.get(Appointment, UUID(slots[0]["id"]))
            self.assertIsNone(old.session_key)
            self.assertEqual(old.owner_note, "Private note")
            self.assertEqual(old.cancellation_reason, "Unavailable")

    async def test_contact_changes_require_new_consent(self):
        path = "/api/v1/business"
        profile = {
            "industry": "services",
            "name": "Example",
            "contact_email": "first@example.com",
            "phone": "+12345678901",
            "booking_zone": "Europe/London",
        }
        r = await self.http.put(path, json=profile)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["booking_zone"], "Europe/London")
        settings = await self.http.put(
            path + "/follow-up",
            json={
                "capture_leads": True,
                "show_contacts": True,
                "public_fields": ["email"],
            },
        )
        self.assertEqual(settings.json()["contacts"], {"email": "first@example.com"})
        r = await self.http.put(
            path, json={**profile, "contact_email": "new@example.com"}
        )
        self.assertEqual(r.json()["public_contacts"], {})
        stale = await self.http.put(
            path + "/follow-up",
            json={
                "capture_leads": True,
                "show_contacts": True,
                "public_fields": ["email"],
                "contact_preview": {"email": "first@example.com"},
            },
        )
        self.assertEqual(stale.status_code, 409)
        self.assertFalse((await self.http.get(path + "/follow-up")).json()["contacts"])

    async def test_whatsapp_signup(self):
        import hashlib
        import hmac
        import time

        from cryptography.fernet import Fernet
        from pydantic import SecretStr

        from app.models.bot import WhatsAppLink
        from app.services.whatsapp import READY
        from app.workers import whatsapp_tasks as tasks

        await self.publish()
        path = "/api/v1/bot/whatsapp"
        phone = "12345678901"
        waba = "34567890123"
        self.enterContext(
            patch.multiple(
                settings,
                WHATSAPP_APP_SECRET=SecretStr("secret"),
                WHATSAPP_TOKEN_KEY=SecretStr(Fernet.generate_key().decode()),
                WHATSAPP_VERIFY_TOKEN=SecretStr("verify"),
                WHATSAPP_APP_ID="123456",
                WHATSAPP_CONFIG_ID="456789",
                WHATSAPP_NUMBERS=SecretStr("{}"),
            )
        )
        self.enterContext(patch.object(tasks, "AsyncSessionLocal", self.sessions))
        send = self.enterContext(patch.object(tasks, "send"))
        self.enterContext(
            patch(
                "app.api.routers.whatsapp.display_number", return_value="+923001111111"
            )
        )
        sync = []

        async def graph(method, edge, token=None, **kwargs):
            if edge == "oauth/access_token":
                return {"access_token": "private-business-token"}
            self.assertEqual(token, "private-business-token")
            if edge == waba + "/phone_numbers":
                return {
                    "data": [
                        dict(
                            id=phone,
                            display_phone_number="+923001111111",
                            is_on_biz_app=True,
                            platform_type="CLOUD_API",
                        )
                    ]
                }
            if edge == phone + "/smb_app_data":
                sync.append(kwargs["json"]["sync_type"])
                if len(sync) == 2:
                    raise AppException("retry", 502)
                return {"request_id": sync[-1]}
            self.assertEqual(edge, waba + "/subscribed_apps")
            return {"success": True}

        self.enterContext(patch("app.services.whatsapp_signup.call", side_effect=graph))
        self.enterContext(patch("app.api.routers.whatsapp.call", side_effect=graph))
        other = {"test-role": "other"}

        async def payload(headers=None):
            nonce = (await self.http.post(path + "/start", headers=headers)).json()[
                "nonce"
            ]
            return dict(nonce=nonce, code="test", waba=waba, coexist=True)

        data = await payload()

        async def finish(data, headers=None):
            return (
                await self.http.post(path + "/connect", json=data, headers=headers)
            ).status_code

        self.assertEqual(await finish(data, other), 409)
        self.assertEqual(await finish(dict(await payload(), phone="987654321")), 422)
        self.assertEqual(await finish(data), 502)
        self.assertTrue((await self.http.get(path)).json()["incomplete"])
        self.assertEqual(await finish(data), 409)
        self.assertEqual(await finish(await payload()), 200)
        self.assertEqual(await finish(await payload(other), other), 409)
        self.assertEqual(sync, ["smb_app_state_sync", "history", "history"])
        result = await self.http.put(path, json={"enabled": True})
        self.assertTrue(result.json()["linked"])
        self.assertNotIn("private-business-token", result.text)
        async with self.sessions() as db:
            link = await db.get(WhatsAppLink, UUID(result.json()["workspace"]))
            self.assertNotIn("private-business-token", link.ciphertext)
        redis = await self.enterAsyncContext(
            Redis.from_url(TEST_REDIS, decode_responses=True)
        )

        async def event(field="messages", account=waba, mid=None):
            echo = field == "smb_message_echoes"
            msg = {
                "id": mid or str(uuid4()),
                "type": "text",
                "timestamp": str(int(time.time())),
                "text": {"body": "Hello"},
                "to" if echo else "from": "923001234567",
            }
            value = {
                "metadata": {"phone_number_id": phone},
                "message_echoes" if echo else "messages": [msg],
            }
            if field == "history":
                value["history"] = [{"metadata": {"progress": 100}}]
            if field == "account_update":
                value = {"event": "PARTNER_REMOVED", "waba_info": {"waba_id": waba}}
            body = json.dumps(
                {
                    "object": "whatsapp_business_account",
                    "entry": [
                        {"id": account, "changes": [{"field": field, "value": value}]}
                    ],
                }
            ).encode()
            signature = (
                "sha256=" + hmac.new(b"secret", body, hashlib.sha256).hexdigest()
            )
            response = await self.http.post(
                "/api/v1/webhooks/whatsapp",
                content=body,
                headers={"x-hub-signature-256": signature},
            )
            self.assertEqual(response.status_code, 200)

        await event(account="9999999")
        await event("history")
        self.assertEqual((await self.http.get(path)).json()["sync_progress"], 100)
        self.assertEqual(await redis.zcard(READY), 0)
        await event()
        (chat,) = await redis.zrange(READY, 0, -1)
        await tasks.process_chat(redis, chat)
        self.assertEqual(send.await_count, 1)
        await event()
        echo_id = str(uuid4())
        for _ in range(2):
            await event("smb_message_echoes", mid=echo_id)
        await tasks.process_chat(redis, chat)
        await event()
        self.assertEqual(await redis.zcard(READY), 0)
        self.assertEqual(send.await_count, 1)
        self.assertEqual(len((await self.http.get(path)).json()["staff"]), 1)
        self.assertTrue((await self.http.delete(path)).json()["unsubscribed"])
        self.assertFalse((await self.http.get(path)).json()["configured"])

        self.assertEqual(await finish(await payload()), 200)
        await event("account_update", account="999999")
        self.assertFalse((await self.http.get(path)).json()["configured"])

    async def test_whatsapp_receptionist(self):
        import hashlib
        import hmac
        import time

        from pydantic import SecretStr

        from app.services.whatsapp import READY
        from app.workers import whatsapp_tasks as tasks

        await self.publish()
        owner_path = "/api/v1/bot/whatsapp"
        hook = "/api/v1/webhooks/whatsapp"
        phone = "1234567890"
        workspace = (await self.http.get(owner_path)).json()["workspace"]
        config = {phone: {"bot": workspace, "token": "dummy-token"}}
        self.enterContext(
            patch.multiple(
                settings,
                WHATSAPP_APP_SECRET=SecretStr("local-test"),
                WHATSAPP_VERIFY_TOKEN=SecretStr("challenge-token"),
                WHATSAPP_NUMBERS=SecretStr(json.dumps(config)),
            )
        )
        self.enterContext(
            patch(
                "app.api.routers.whatsapp.display_number", return_value="+923001111111"
            )
        )
        self.enterContext(patch.object(tasks, "AsyncSessionLocal", self.sessions))
        send = self.enterContext(patch.object(tasks, "send"))
        check = await self.http.get(
            hook,
            params={
                "hub.mode": "subscribe",
                "hub.verify_token": "challenge-token",
                "hub.challenge": "103",
            },
        )
        self.assertEqual(check.text, "103")
        self.assertEqual((await self.http.post(hook, json={})).status_code, 403)
        enabled = {"enabled": True}
        other = await self.http.put(
            owner_path, json=enabled, headers={"test-role": "other"}
        )
        self.assertEqual(other.status_code, 409)
        connected = await self.http.put(owner_path, json=enabled)
        self.assertTrue(connected.json()["linked"], connected.text)
        self.assertNotIn("dummy-token", connected.text)
        await self.http.put(
            "/api/v1/business/follow-up",
            json={"capture_leads": True, "show_contacts": False},
        )
        start = datetime.now(UTC) + timedelta(days=2)
        schedule = "/api/v1/bot/appointments"
        offered = await self.http.post(
            schedule, json={"starts_at": start.isoformat(), "count": 1}
        )
        self.assertEqual(offered.status_code, 201)
        redis = await self.enterAsyncContext(
            Redis.from_url(TEST_REDIS, decode_responses=True)
        )

        async def chat(text, duplicate=False, expect=True, retry=False):
            body = json.dumps(
                {
                    "object": "whatsapp_business_account",
                    "entry": [
                        {
                            "changes": [
                                {
                                    "field": "messages",
                                    "value": {
                                        "metadata": {"phone_number_id": phone},
                                        "messages": [
                                            {
                                                "type": "text",
                                                "from": "923001234567",
                                                "id": str(uuid4()),
                                                "timestamp": str(int(time.time())),
                                                "text": {"body": text},
                                            }
                                        ],
                                    },
                                }
                            ]
                        }
                    ],
                }
            ).encode()
            headers = {
                "x-hub-signature-256": "sha256="
                + hmac.new(b"local-test", body, hashlib.sha256).hexdigest()
            }
            before = send.await_count
            for _ in range(2 if duplicate else 1):
                response = await self.http.post(hook, content=body, headers=headers)
                self.assertEqual(response.status_code, 200)
            for key in await redis.zrange(READY, 0, -1):
                await tasks.process_chat(redis, key)
                if retry:
                    await tasks.process_chat(redis, key)
            self.assertEqual(send.await_count, before + int(expect) + int(retry), text)
            self.assertEqual(await redis.zcard(READY), 0)
            return send.await_args.args[-1]

        self.assertIn("Test clinic", await chat("Hello", True))
        self.assertIn("9 AM", await chat("When do you open?"))

        async def translated(prompt, system, **kwargs):
            question = json.loads(prompt)["question"]
            if question.startswith("آپ"):
                self.assertIn("Use Urdu script", system)
                answer = "کلینک صبح نو بجے کھلتا ہے۔"
            else:
                self.assertIn("Roman Urdu", system)
                answer = "Clinic subah 9 bajay khulta hai."
            yield json.dumps(
                {
                    "status": "answered",
                    "answer": answer + " [Source 1]",
                    "evidence": [{"source": 1, "quote": "The clinic opens at 9 AM."}],
                }
            )

        self.model.return_value.generate.side_effect = translated
        self.assertIn("صبح نو", await chat("آپ کب کھلتے ہیں؟"))
        self.assertIn("subah 9", await chat("Aap kab khultay hain?"))
        self.assertIn("نام", await chat("مجھے کال کریں"))
        self.assertIn("ہاں", await chat("احمد"))
        await chat("نہیں")
        self.assertFalse((await self.http.get("/api/v1/bot/leads")).json())
        self.assertIn("naam", await chat("Mujhe call karein"))
        self.assertIn("HAAN", await chat("Ahmed"))
        self.assertIn("save ho gayi", await chat("haan", True))
        leads = (await self.http.get("/api/v1/bot/leads")).json()
        self.assertEqual(len(leads), 1)
        self.assertEqual(leads[0]["source_channel"], "whatsapp")
        self.assertEqual(leads[0]["phone"], "+923001234567")
        self.assertIn("وقت", await chat("ملاقات کا وقت لینا ہے"))
        self.assertIn("نام", await chat("۱"))
        await chat("علی")
        self.assertIn("دوبارہ", await chat("bad-email"))
        await chat("ali@example.com")
        self.assertIn("ہاں", await chat("مشاورت"))
        self.assertIsNone((await self.http.get(schedule)).json()[0]["email"])
        self.assertIn("تصدیق ہو گئی", await chat("ہاں", True))
        slot = (await self.http.get(schedule)).json()[0]
        self.assertEqual(slot["channel"], "whatsapp")
        self.assertEqual(slot["email"], "ali@example.com")
        send.side_effect = [TimeoutError(), None]
        before = self.rank.await_count
        await chat("Clinic kab khulta hai?", retry=True)
        self.assertEqual(self.rank.await_count, before + 1)
        await self.http.put(owner_path, json={"enabled": False})
        await chat("hello", expect=False)

    async def test_appointment_race_and_isolation(self):
        slug = await self.publish()
        path = "/api/v1/bot/appointments"
        start = datetime.now(UTC) + timedelta(days=1)
        data = {"starts_at": start.isoformat(), "count": 2}
        for status in (201, 409):
            self.assertEqual(
                (await self.http.post(path, json=data)).status_code, status
            )

        async def resolve():
            return (
                await self.http.post("/api/v1/hosted/resolve", json={"slug": slug})
            ).json()

        a, b = await resolve(), await resolve()
        slot = a["slots"][0]["id"]
        self.assertEqual(set(a["slots"][0]), {"id", "starts_at"})

        async def book(session):
            return await self.http.post(
                "/api/v1/hosted/book",
                json=dict(
                    slug=slug,
                    slot=slot,
                    session=session,
                    name="Visitor",
                    email="v@example.com",
                    topic="Consultation",
                ),
            )

        mail = self.enterContext(patch("app.services.appointments.send_email"))
        self.enterContext(
            patch.multiple(settings, SMTP_HOST="mock", SMTP_FROM="test@example.com")
        )
        results = await asyncio.gather(book(a["session"]), book(b["session"]))
        codes = [r.status_code for r in results]
        self.assertEqual(sorted(codes), [200, 409])
        self.assertEqual(
            (await book([a, b][codes.index(200)]["session"])).status_code, 200
        )
        mail.assert_called_once()
        self.assertEqual(mail.call_args.args[0]["To"], "verified@example.com")
        self.assertNotIn("v@example.com", mail.call_args.args[0].as_string())
        self.assertEqual(len((await resolve())["slots"]), 1)
        self.assertEqual(
            (await self.http.get(path, headers={"test-role": "other"})).json(), []
        )
        self.assertEqual((await self.http.delete(f"{path}/{slot}")).status_code, 409)
        self.assertEqual(
            (
                await self.http.put(f"{path}/{slot}", json={"contacted": True})
            ).status_code,
            200,
        )
        self.assertTrue((await self.http.get(path)).json()[0]["contacted"])
        self.assertEqual(
            (await self.http.delete(f"{path}/{slot}?booked=true")).status_code, 200
        )

    async def test_widget_booking_requires_authorized_origin_and_session(self):
        frontend = "https://folio.example"
        origin = "https://studio.example"
        self.enterContext(patch.object(settings, "ALLOWED_ORIGINS", frontend))
        await self.publish()
        widget = (await self.http.get("/api/v1/bot/widget")).json()
        result = await self.http.put(
            "/api/v1/bot/widget",
            json=dict(
                website=origin,
                accent="#fff1ab",
                enabled=True,
                revision=widget["revision"],
            ),
        )
        self.assertEqual(result.status_code, 200)
        path = "/api/v1/bot/appointments"
        await self.http.post(
            path,
            json=dict(
                starts_at=(datetime.now(UTC) + timedelta(days=1)).isoformat(), count=1
            ),
        )
        base = "/api/v1/hosted/widget/" + widget["public_id"]
        headers = {"origin": frontend}
        profile = (
            await self.http.post(
                base + "/resolve", json={"origin": origin}, headers=headers
            )
        ).json()
        data = dict(
            slot=profile["slots"][0]["id"],
            session=profile["session"],
            name="Visitor",
            email="v@example.com",
            topic="Demo",
            origin=origin,
        )
        for override, expected in [
            ({"origin": "https://other.example"}, 404),
            ({"session": "x" * 43}, 409),
            ({}, 200),
        ]:
            result = await self.http.post(
                base + "/book", headers=headers, json={**data, **override}
            )
            self.assertEqual(result.status_code, expected, result.text)
        self.assertEqual(
            (await self.http.get(path)).json()[0]["channel"], "widget_chat"
        )

    async def test_owned_public_channels_without_clerk(self):
        self.enterContext(patch.object(settings, "AUTH_PROVIDER", "owned"))
        async with self.sessions.begin() as db:
            owner = await db.get(User, self.owner)
            owner.clerk_user_id = None
            owner.email_verified_at = datetime.now(UTC)
        self.publisher_profile.side_effect = AssertionError("Unexpected Clerk request")
        await self.check_widget_and_link()
        self.publisher_profile.assert_not_called()

    async def test_unverified_owned_frame_is_unavailable(self):
        self.enterContext(patch.object(settings, "AUTH_PROVIDER", "owned"))
        async with self.sessions.begin() as db:
            owner = await db.get(User, self.owner)
            owner.clerk_user_id = None
            owner.email_verified_at = datetime.now(UTC)
        slug = await self.publish()
        path = "/api/v1/bot/widget"
        profile = (await self.http.get(path)).json()
        response = await self.http.put(
            path,
            json={
                "website": "https://clinic.example",
                "enabled": True,
                "revision": profile["revision"],
                "accent": "blue",
                "icon": "chat",
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        frame = "/api/v1/hosted/widget/" + profile["public_id"] + "/frame"
        self.assertEqual((await self.http.get(frame)).status_code, 200)
        async with self.sessions.begin() as db:
            owner = await db.get(User, self.owner)
            owner.email_verified_at = None
        self.assertEqual((await self.http.get(frame)).status_code, 404)
        result = await self.http.post("/api/v1/hosted/resolve", json={"slug": slug})
        self.assertEqual(result.status_code, 404)

    async def test_widget_check_in_and_chat_share_scope_and_survive_hosted_link_toggle(
        self,
    ):
        await self.check_widget_and_link()

    async def check_widget_and_link(self):
        frontend = "https://folio.example"
        approved = "https://www.clinic.example"
        self.enterContext(patch.object(settings, "ALLOWED_ORIGINS", frontend))
        await self.publish()
        original = (await self.http.get("/api/v1/bot/widget")).json()
        self.assertEqual(original["icon"], "chat")
        update = {
            "website": approved + "/book",
            "accent": "#fff1ab",
            "icon": "headset",
            "apply_to_chat": True,
            "enabled": True,
            "revision": original["revision"],
        }
        configured = await self.http.put("/api/v1/bot/widget", json=update)
        self.assertEqual(configured.status_code, 200, configured.text)
        widget = configured.json()
        self.assertEqual(widget["hosted_accent"], "#fff1ab")
        link_profile = await self.http.post(
            "/api/v1/hosted/resolve",
            json={"slug": (await self.http.get("/api/v1/bot")).json()["hosted_slug"]},
        )
        self.assertEqual(link_profile.status_code, 200)
        self.assertEqual(link_profile.json()["hosted_accent"], "#fff1ab")
        self.assertEqual(link_profile.json()["icon"], "headset")
        self.assertIsNone(widget["last_seen_at"])
        base = f"/api/v1/hosted/widget/{widget['public_id']}"
        self.assertEqual(
            (await self.http.get(base + "/frame")).json(),
            {
                "origin": approved,
                "alternate_origin": None,
                "accent": "#fff1ab",
                "icon": "headset",
            },
        )
        blocked = await self.http.post(
            base + "/resolve",
            json={"origin": "https://clinic.example"},
            headers={"origin": frontend},
        )
        self.assertEqual(blocked.status_code, 404)
        missing_folio_origin = await self.http.post(
            base + "/check-in",
            json={"origin": approved},
        )
        self.assertEqual(missing_folio_origin.status_code, 404)
        check_in = await self.http.post(
            base + "/check-in",
            json={"origin": approved},
            headers={"origin": frontend},
        )
        self.assertEqual(check_in.status_code, 204, check_in.text)
        self.assertIsNotNone(
            (await self.http.get("/api/v1/bot/widget")).json()["last_seen_at"]
        )
        session = await self.http.post(
            base + "/resolve",
            json={"origin": approved},
            headers={"origin": frontend},
        )
        self.assertEqual(session.status_code, 200, session.text)
        payload = {
            "origin": approved,
            "session": session.json()["session"],
            "message": "Hey, what are your hours?",
        }
        await self.http.put("/api/v1/bot/hosted-link", json={"enabled": False})
        for message in ("hey", "HEY??", "Hi there!", "Thanks!"):
            response = await self.http.post(
                base + "/chat",
                json={**payload, "message": message},
                headers={"origin": frontend, "accept": "text/event-stream"},
            )
            events = stream_events(response)
            self.assertEqual([event["type"] for event in events], ["reply"])
            self.assertTrue(events[0]["reply"]["answered"])
            self.assertIsNone(events[0]["reply"]["question_id"])
        self.assertEqual(
            (await self.http.get("/api/v1/usage")).json()["messages"]["used"], 0
        )
        answer = await self.http.post(
            base + "/chat",
            json=payload,
            headers={"origin": frontend, "accept": "text/event-stream"},
        )
        self.assertEqual(answer.status_code, 200, answer.text)
        reply = stream_events(answer)[-1]["reply"]
        self.assertTrue(UUID(reply.pop("question_id")))
        self.assertEqual(
            reply,
            {"answer": "It opens at 9 AM.", "answered": True, "sources": []},
        )
        self.assertEqual(
            (await self.http.get("/api/v1/usage")).json()["messages"]["used"], 1
        )
        self.assertEqual(
            len((await self.http.get("/api/v1/bot/questions")).json()["questions"]), 1
        )

        paused = await self.http.put(
            "/api/v1/bot/widget",
            json={**update, "enabled": False, "revision": widget["revision"]},
        )
        self.assertEqual(paused.status_code, 200)
        self.assertEqual((await self.http.get(base + "/frame")).status_code, 404)
        resumed = await self.http.put(
            "/api/v1/bot/widget",
            json={**update, "revision": paused.json()["revision"]},
        )
        self.assertEqual(resumed.status_code, 200)
        previous_session = await self.http.post(
            base + "/chat", json=payload, headers={"origin": frontend}
        )
        self.assertEqual(previous_session.status_code, 409)
        new_website = await self.http.put(
            "/api/v1/bot/widget",
            json={
                **update,
                "website": "new.clinic.example",
                "revision": resumed.json()["revision"],
            },
        )
        self.assertIsNone(new_website.json()["last_seen_at"])
        self.assertEqual(
            (
                await self.http.post(
                    base + "/resolve",
                    json={"origin": approved},
                    headers={"origin": frontend},
                )
            ).status_code,
            404,
        )

    async def test_widget_accepts_only_explicitly_enabled_www_alias(self):
        await self.publish()
        current = (await self.http.get("/api/v1/bot/widget")).json()
        origin, alias = "https://clinic.example", "https://www.clinic.example"
        headers = {"origin": settings.allowed_origins_list[0]}
        config = {
            "website": origin,
            "accent": "blue",
            "revision": current["revision"],
            "enabled": True,
            "allow_www_alias": True,
        }
        enabled = await self.http.put("/api/v1/bot/widget", json=config)
        self.assertEqual(enabled.status_code, 200, enabled.text)
        url = f"/api/v1/hosted/widget/{current['public_id']}"
        self.assertEqual(
            (await self.http.get(f"{url}/frame")).json()["alternate_origin"], alias
        )
        for site in (origin, alias):
            response = await self.http.post(
                f"{url}/resolve", json={"origin": site}, headers=headers
            )
            self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            (
                await self.http.post(
                    f"{url}/resolve",
                    json={"origin": "https://booking.clinic.example"},
                    headers=headers,
                )
            ).status_code,
            404,
        )
        self.assertEqual(
            (
                await self.http.post(
                    f"{url}/check-in", json={"origin": alias}, headers=headers
                )
            ).status_code,
            204,
        )
        config.update(revision=enabled.json()["revision"], allow_www_alias=False)
        self.assertEqual(
            (await self.http.put("/api/v1/bot/widget", json=config)).status_code, 200
        )
        self.assertEqual(
            (
                await self.http.post(
                    f"{url}/resolve", json={"origin": alias}, headers=headers
                )
            ).status_code,
            404,
        )

    async def visitor(self, slug: str) -> str:
        opened = await self.http.post("/api/v1/hosted/resolve", json={"slug": slug})
        self.assertEqual(opened.status_code, 200, opened.text)
        self.assertEqual(opened.headers["cache-control"], "no-store")
        return opened.json()["session"]

    async def ask(self, slug, session, question):
        return await self.http.post(
            "/api/v1/hosted/chat",
            json={
                "slug": slug,
                "session": session,
                "message": question,
            },
        )

    async def test_verified_publishing_requires_confirmation_and_owned_ready_files(
        self,
    ):
        self.assertEqual(
            (await self.settings([self.public], confirmed=False)).status_code, 422
        )
        self.assertEqual((await self.settings([self.foreign])).status_code, 422)
        self.assertEqual((await self.settings([self.unready])).status_code, 422)
        self.assertEqual((await self.settings([self.public])).status_code, 200)
        with patch("app.services.hosted_chat.verified_clerk_profile") as profile:
            profile.side_effect = AuthenticationError("Email is unverified")
            blocked = await self.http.put(
                "/api/v1/bot/hosted-link", json={"enabled": True}
            )
            self.assertEqual(blocked.status_code, 401)

    async def test_visitor_and_preview_share_owner_allowance_and_mask_the_inbox(self):
        slug = await self.publish()
        session = await self.visitor(slug)
        preview = await self.http.post("/api/v1/bot/preview")
        preview_session = preview.json()["session"]
        self.assertEqual(
            (await self.ask(slug, preview_session, "Hours?")).status_code, 409
        )
        reply = (await self.ask(slug, session, "When do you open?")).json()
        self.assertTrue(UUID(reply.pop("question_id")))
        self.assertEqual(
            reply,
            {"answer": "It opens at 9 AM.", "answered": True, "sources": []},
        )
        self.assertEqual(
            (await self.ask(slug, session, "My email is visitor@example.com")).json()[
                "answer"
            ],
            "Call reception.",
        )
        self.assertEqual(self.rank.await_count, 1)
        result = await self.http.post(
            "/api/v1/bot/preview/chat",
            json={"session": preview_session, "message": "When do you open?"},
        )
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["sources"][0]["name"], "Public FAQ")
        self.assertEqual(
            (await self.http.get("/api/v1/usage")).json()["messages"]["used"], 3
        )

        async with self.sessions.begin() as db:
            db.add(
                VisitorQuestion(
                    bot_id=self.bot,
                    question="Expired example",
                    answered=False,
                    created_at=datetime.now(UTC) - timedelta(days=8),
                )
            )
        inbox = (await self.http.get("/api/v1/bot/questions")).json()["questions"]
        self.assertEqual(len(inbox), 2)
        self.assertNotIn("visitor@example.com", str(inbox))
        stranger = {"test-role": "other"}
        answered = next(question for question in inbox if question["answered"])
        details = f"/api/v1/bot/questions/{answered['id']}/sources"
        self.assertEqual(
            (await self.http.get(details)).json(), {"sources": ["FAQ.pdf"]}
        )
        self.assertEqual(
            (await self.http.get(details, headers=stranger)).status_code, 404
        )
        self.assertEqual(
            (await self.http.get("/api/v1/bot/questions", headers=stranger)).json()[
                "questions"
            ],
            [],
        )
        item = inbox[0]["id"]
        await self.http.delete(f"/api/v1/bot/questions/{item}", headers=stranger)
        self.assertEqual(
            len((await self.http.get("/api/v1/bot/questions")).json()["questions"]), 2
        )
        await self.http.delete(f"/api/v1/bot/questions/{item}")
        self.assertEqual(
            len((await self.http.get("/api/v1/bot/questions")).json()["questions"]), 1
        )

    async def test_visitor_verification_reuses_a_bounded_positive_cache(self):
        slug = await self.publish()
        self.publisher_profile.assert_awaited_once()
        self.publisher_profile.side_effect = AppException("Clerk unavailable", 503)

        session = await self.visitor(slug)
        self.assertEqual((await self.ask(slug, session, "Hours?")).status_code, 200)
        self.publisher_profile.assert_awaited_once()

        async with self.sessions() as db:
            key = publisher_verification_key(await db.get(User, self.owner))
        async with Redis.from_url(TEST_REDIS) as redis:
            self.assertIn(await redis.ttl(key), range(1, 601))
            await redis.delete(key)
        denied = await self.http.post("/api/v1/hosted/resolve", json={"slug": slug})
        self.assertEqual(denied.status_code, 503)
        self.assertEqual(self.publisher_profile.await_count, 2)

    async def test_publishing_refreshes_clerk_verification_even_with_warm_cache(self):
        slug = await self.publish()
        self.publisher_profile.side_effect = AuthenticationError("Email is unverified")
        denied = await self.http.put("/api/v1/bot/hosted-link", json={"enabled": True})
        self.assertEqual(denied.status_code, 401)
        self.assertEqual(self.publisher_profile.await_count, 2)
        resolution = await self.http.post("/api/v1/hosted/resolve", json={"slug": slug})
        self.assertEqual(resolution.status_code, 404)

    async def test_booking_dates_times_and_prices_remain_in_the_owner_inbox(self):
        slug = await self.publish()
        session = await self.visitor(slug)
        public_questions = [
            "Are you open on 12-12-2026?",
            "Can I book on 2026-12-12 at 12:30:00?",
            "Is the charge PKR 12,500.00?",
            "Is a PKR 1000000000 budget enough?",
        ]
        for question in public_questions:
            response = await self.ask(slug, session, question)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(response.json()["answered"])

        async with self.sessions() as db:
            stored = (
                await db.scalars(
                    select(VisitorQuestion.question).where(
                        VisitorQuestion.bot_id == self.bot
                    )
                )
            ).all()
        self.assertCountEqual(stored, public_questions)

    def test_contact_filter_recognizes_regional_phone_formats(self):
        from app.rag.hosted_answer import contains_contact_details

        for question in (
            "Call +92 (300) 123-4567 please",
            "واتس ایپ نمبر ۰۳۰۰۱۲۳۴۵۶۷ ہے",
            "Text 0300-1234567.",
            "My number is (202) 555-0147",
            "Phone: 555-0147",
            "Email visitor@example.com",
        ):
            with self.subTest(question=question):
                self.assertTrue(contains_contact_details(question))

    async def test_source_changes_pause_and_new_links_revoke_visitor_context(self):
        slug = await self.publish()
        session = await self.visitor(slug)
        self.assertEqual((await self.ask(slug, session, "Hours?")).status_code, 200)
        self.assertEqual((await self.settings([self.private])).status_code, 409)
        path = "/api/v1/bot"
        current = (await self.http.get(path)).json()
        draft = await self.http.put(
            path + "/draft",
            json={"revision": current["revision"], "source_ids": [str(self.private)]},
        )
        version = {
            "revision": current["revision"],
            "draft_id": draft.json()["draft"]["id"],
        }
        async with self.sessions.begin() as db:
            bot = await db.get(Bot, self.bot)
            bot.source_draft = {**bot.source_draft, "tested": True}
        self.assertEqual(
            (await self.http.post(path + "/draft/apply", json=version)).status_code, 200
        )
        self.assertEqual(
            (await self.ask(slug, session, "Repeat that")).status_code, 409
        )
        paused = await self.http.put("/api/v1/admin/public-bots", json={"paused": True})
        self.assertEqual(paused.status_code, 403)
        admin = {"test-role": "admin"}
        paused = await self.http.put(
            "/api/v1/admin/public-bots", json={"paused": True}, headers=admin
        )
        self.assertTrue(paused.json()["paused"])
        profile = (await self.http.get("/api/v1/bot")).json()
        self.assertTrue(profile["paused"])
        self.assertEqual(profile["pause_reason"], "admin")
        blocked = await self.http.put("/api/v1/bot/hosted-link", json={"enabled": True})
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(
            (
                await self.http.post("/api/v1/hosted/resolve", json={"slug": slug})
            ).status_code,
            404,
        )
        await self.http.put(
            "/api/v1/admin/public-bots", json={"paused": False}, headers=admin
        )
        profile = (await self.http.get("/api/v1/bot")).json()
        self.assertFalse(profile["paused"])
        self.assertIsNone(profile["pause_reason"])
        before_pause = await self.visitor(slug)
        disabled = await self.http.put(
            "/api/v1/bot/hosted-link", json={"enabled": False}
        )
        self.assertEqual(disabled.json()["hosted_slug"], slug)
        lookup = "/api/v1/hosted/resolve"
        self.assertEqual(
            (await self.http.post(lookup, json={"slug": slug})).status_code, 404
        )
        restored = await self.http.put(
            "/api/v1/bot/hosted-link", json={"enabled": True}
        )
        self.assertEqual(restored.json()["hosted_slug"], slug)
        self.assertEqual(
            (await self.ask(slug, before_pause, "Hours?")).status_code, 409
        )
        active_session = await self.visitor(slug)
        reset = "/api/v1/bot/hosted-link/reset"
        replaced = await self.http.post(reset, json={"slug": slug})
        new_slug = replaced.json()["hosted_slug"]
        self.assertNotEqual(new_slug, slug)
        self.assertTrue(replaced.json()["enabled"])
        self.assertEqual(
            (await self.http.post(reset, json={"slug": slug})).status_code, 409
        )
        self.assertEqual(
            (await self.ask(new_slug, active_session, "Hours?")).status_code, 409
        )
        self.assertEqual(
            (
                await self.http.post("/api/v1/hosted/resolve", json={"slug": slug})
            ).status_code,
            404,
        )
        await self.visitor(new_slug)
        await self.http.put("/api/v1/bot/hosted-link", json={"enabled": False})
        reset_off = await self.http.post(reset, json={"slug": new_slug})
        off_slug = reset_off.json()["hosted_slug"]
        self.assertNotEqual(off_slug, new_slug)
        self.assertFalse(reset_off.json()["enabled"])
        self.assertEqual(
            (await self.http.post(lookup, json={"slug": off_slug})).status_code, 404
        )
        enabled = await self.http.put("/api/v1/bot/hosted-link", json={"enabled": True})
        self.assertEqual(enabled.json()["hosted_slug"], off_slug)
        self.assertEqual(
            (await self.http.post(lookup, json={"slug": new_slug})).status_code, 404
        )
        await self.visitor(off_slug)
        async with self.sessions() as db:
            audit = (
                await db.scalars(
                    select(PublicBotAudit.paused).where(
                        PublicBotAudit.actor_id == self.admin
                    )
                )
            ).all()
            self.assertCountEqual(audit, [True, False])

    async def test_daily_limits_and_provider_failures_do_not_create_inbox_rows(self):
        slug = await self.publish()
        session = await self.visitor(slug)
        self.rank.side_effect = RuntimeError("Synthetic retrieval failure")
        result = await self.ask(slug, session, "When do you open?")
        self.assertEqual(result.status_code, 503)
        self.assertEqual(
            (await self.http.get("/api/v1/usage")).json()["messages"]["used"], 0
        )
        for _ in range(50):
            reservation = await reserve_daily_usage(self.owner, "UTC", "messages", 50)
            await reservation.settle()
        result = await self.ask(slug, session, "When do you open?")
        self.assertEqual(result.json()["error_code"], "DAILY_MESSAGE_LIMIT")
        self.assertEqual(
            (await self.http.get("/api/v1/bot/questions")).json()["questions"], []
        )

    async def test_hourly_bot_limit_is_shared_across_public_channels(self):
        slug = await self.publish()
        session = await self.visitor(slug)
        widget = (await self.http.get("/api/v1/bot/widget")).json()
        origin = "https://clinic.example"
        enabled = await self.http.put(
            "/api/v1/bot/widget",
            json={
                "website": origin,
                "accent": "blue",
                "enabled": True,
                "revision": widget["revision"],
            },
        )
        self.assertEqual(enabled.status_code, 200, enabled.text)
        headers = {"origin": settings.allowed_origins_list[0]}
        widget_url = f"/api/v1/hosted/widget/{widget['public_id']}"
        widget_session = await self.http.post(
            f"{widget_url}/resolve", json={"origin": origin}, headers=headers
        )
        self.assertEqual(widget_session.status_code, 200, widget_session.text)
        with patch.object(settings, "HOSTED_BOT_HOURLY_LIMIT", 1):
            self.assertEqual((await self.ask(slug, session, "Hours?")).status_code, 200)
            limited = await self.http.post(
                f"{widget_url}/chat",
                json={
                    "origin": origin,
                    "session": widget_session.json()["session"],
                    "message": "Hours?",
                },
                headers=headers,
            )
        self.assertEqual(limited.status_code, 429, limited.text)
        self.assertEqual(
            (await self.http.get("/api/v1/usage")).json()["messages"]["used"], 1
        )

    async def test_no_relevant_chunks_skip_provider_and_unreviewed_inbox_text(self):
        slug = await self.publish()
        session = await self.visitor(slug)
        self.rank.side_effect = None
        self.rank.return_value = []
        response = await self.ask(slug, session, "What will the weather be tomorrow?")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(response.json()["answered"])
        self.assertEqual(response.json()["answer"], "Call reception.")
        self.model.return_value.generate.assert_not_called()
        self.assertEqual(
            (await self.http.get("/api/v1/bot/questions")).json()["questions"], []
        )

    async def test_hosted_appearance_survives_legacy_updates(self):
        slug = await self.publish()
        widget_accent = (await self.http.get("/api/v1/bot/widget")).json()["accent"]
        current = (await self.http.get("/api/v1/bot")).json()
        updated = await self.http.put(
            "/api/v1/bot",
            json={
                **current,
                "subtitle": "  Booking and opening hours  ",
                "hosted_accent": "violet",
            },
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual((await self.settings([self.public])).status_code, 200)
        profile = (
            await self.http.post("/api/v1/hosted/resolve", json={"slug": slug})
        ).json()
        self.assertEqual(profile["subtitle"], "Booking and opening hours")
        self.assertEqual(profile["hosted_accent"], "violet")
        self.assertEqual(
            (await self.http.get("/api/v1/bot/widget")).json()["accent"], widget_accent
        )

    async def test_stream_withholds_unvalidated_provider_text_and_refunds(self):
        slug = await self.publish()
        session = await self.visitor(slug)

        async def malformed(**kwargs):
            yield '{"status":"answered","answer":"Unvalidated provider draft'

        self.model.return_value.generate.side_effect = malformed
        reply = await self.http.post(
            "/api/v1/hosted/chat",
            json={"slug": slug, "session": session, "message": "Hours?"},
            headers={"accept": "text/event-stream"},
        )
        self.assertEqual(reply.status_code, 200)
        self.assertNotIn("Unvalidated provider draft", reply.text)
        self.assertEqual(
            [event["type"] for event in stream_events(reply)],
            ["progress", "progress", "error"],
        )
        self.assertEqual(
            stream_events(reply)[-1]["error_code"], "HOSTED_ANSWER_INVALID"
        )
        self.assertEqual(
            (await self.http.get("/api/v1/usage")).json()["messages"]["used"], 0
        )
        self.assertEqual(
            (await self.http.get("/api/v1/bot/questions")).json()["questions"], []
        )

    async def test_twenty_independent_visitor_turns_share_the_allowance(self):
        slug = await self.publish()
        second_visitor = await self.enterAsyncContext(
            AsyncClient(
                transport=ASGITransport(app=app, client=(f"test-{uuid4()}", 12345)),
                base_url="http://folio.test",
            )
        )
        sessions = [await self.visitor(slug) for _ in range(20)]

        async def ask(client, session):
            return await client.post(
                "/api/v1/hosted/chat",
                json={"slug": slug, "session": session, "message": "Hours?"},
                headers={"accept": "text/event-stream"},
            )

        replies = await asyncio.gather(
            *(
                ask(self.http if index < 10 else second_visitor, session)
                for index, session in enumerate(sessions)
            )
        )
        for reply in replies:
            self.assertEqual(reply.status_code, 200, reply.text)
            self.assertEqual(reply.headers["x-accel-buffering"], "no")
            events = stream_events(reply)
            self.assertEqual(
                [event["type"] for event in events], ["progress", "progress", "reply"]
            )
            self.assertTrue(events[-1]["reply"]["answered"])
        self.assertEqual(
            (await self.http.get("/api/v1/usage")).json()["messages"]["used"], 20
        )
