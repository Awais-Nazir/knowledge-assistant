import hashlib
from datetime import UTC, datetime, timedelta
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, patch

from app.api.routers.followup import csv_cell
from app.core.config import settings
from app.models import BotSource
from app.models.hosted import VisitorLead, VisitorQuestion
from app.services.hosted_chat import open_session, public_target
from tests import test_business_knowledge as fixtures

DB, REDIS = fixtures.DB, fixtures.REDIS


@skipUnless(DB and REDIS, "Requires isolated PostgreSQL and Redis")
class CustomerFollowupTests(IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.BusinessKnowledgeTests.asyncSetUp
    create_faq = fixtures.BusinessKnowledgeTests.create_faq
    ready_faq = fixtures.BusinessKnowledgeTests.ready_faq

    async def published_session(self):
        self.enterContext(patch.object(settings, "AUTH_PROVIDER", "clerk"))
        response = await self.create_faq()
        source = response.json()["id"]
        await self.ready_faq(source)
        from uuid import UUID

        async with self.sessions.begin() as db:
            from app.models import Bot

            bot = await db.get(Bot, self.bot_id)
            bot.is_enabled = True
            bot.hosted_link_enabled = True
            bot.hosted_slug = "followup___" + self.bot_id.hex
            bot.lead_capture_enabled = True
            db.add(
                BotSource(user_id=self.owner, bot_id=bot.id, document_id=UUID(source))
            )
        self.enterContext(
            patch(
                "app.services.hosted_chat.verify_publisher",
                new=AsyncMock(return_value="verified@example.com"),
            )
        )
        self.enterContext(patch("app.api.routers.followup.rate_limit", new=AsyncMock()))
        async with self.sessions() as db:
            target = await public_target(db, "followup___" + self.bot_id.hex)
            return {
                "slug": target.bot.hosted_slug,
                "session": await open_session(target),
            }

    async def test_consent_window_and_expiry(self):
        from app.models.user import User
        from sqlalchemy import select

        channel = await self.published_session()
        payload = {
            **channel,
            "name": "Test request",
            "phone": "0300 1234567",
            "consent": True,
        }
        for plan, expected in [
            ("trial", 7),
            ("starter", 30),
            ("pro", 60),
            ("business", 90),
        ]:
            async with self.sessions.begin() as db:
                owner = await db.get(User, self.owner)
                owner.plan = plan
                owner.billing_enabled = True
                owner.plan_expires_at = datetime.now(UTC) + timedelta(days=10)
            response = await self.http.post(
                "/api/v1/hosted/leads", json={**payload, "retention_days": 90}
            )
            self.assertEqual(response.status_code, 201, response.text)
            self.assertEqual(response.json()["retention_days"], expected)
            row = (await self.http.get("/api/v1/bot/leads")).json()[0]
            self.assertEqual(
                datetime.fromisoformat(row["expires_at"])
                - datetime.fromisoformat(row["consented_at"]),
                timedelta(days=expected),
            )
            for seconds, visible in [(60, True), (-60, False)]:
                async with self.sessions.begin() as db:
                    lead = await db.scalar(
                        select(VisitorLead).where(VisitorLead.bot_id == self.bot_id)
                    )
                    lead.expires_at = datetime.now(UTC) + timedelta(seconds=seconds)
                self.assertEqual(
                    bool((await self.http.get("/api/v1/bot/leads")).json()), visible
                )
                export = await self.http.get("/api/v1/bot/inquiries.csv?scope=leads")
                self.assertEqual("Test request" in export.text, visible)
        legacy = await self.http.post("/api/v1/hosted/leads", json=payload)
        self.assertEqual(legacy.json()["retention_days"], 7)

    async def test_consent_real_session_and_owner_isolation(self):
        channel = await self.published_session()
        payload = {
            **channel,
            "name": "Prospective customer",
            "phone": "0300 1234567",
            "consent": False,
        }
        self.assertEqual(
            (await self.http.post("/api/v1/hosted/leads", json=payload)).status_code,
            422,
        )
        payload["consent"] = True
        bad = {**payload, "session": "x" * 43}
        self.assertEqual(
            (await self.http.post("/api/v1/hosted/leads", json=bad)).status_code, 409
        )
        response = await self.http.post("/api/v1/hosted/leads", json=payload)
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(
            (await self.http.post("/api/v1/hosted/leads", json=payload)).status_code,
            201,
        )
        rows = (await self.http.get("/api/v1/bot/leads")).json()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["phone"], "+923001234567")
        self.assertEqual(rows[0]["source_channel"], "hosted")
        self.assertIsNone(rows[0]["source_origin"])
        self.actor = self.other
        self.assertEqual((await self.http.get("/api/v1/bot/leads")).json(), [])
        self.assertEqual(
            (
                await self.http.put(
                    "/api/v1/bot/leads/" + rows[0]["id"] + "/follow-up",
                    json={"needs_follow_up": False},
                )
            ).status_code,
            404,
        )

    async def test_feedback_binds_to_the_session_and_followup_to_owner(self):
        channel = await self.published_session()
        async with self.sessions.begin() as db:
            question = VisitorQuestion(
                bot_id=self.bot_id,
                question="Admission deadline?",
                answered=False,
                session_hash=hashlib.sha256(channel["session"].encode()).hexdigest(),
            )
            db.add(question)
            await db.flush()
            question_id = str(question.id)
        payload = {**channel, "question_id": question_id, "helpful": False}
        self.assertEqual(
            (await self.http.post("/api/v1/hosted/feedback", json=payload)).status_code,
            204,
        )
        async with self.sessions() as db:
            target = await public_target(db, channel["slug"])
            other_session = await open_session(target)
        payload["session"] = other_session
        self.assertEqual(
            (await self.http.post("/api/v1/hosted/feedback", json=payload)).status_code,
            404,
        )
        path = "/api/v1/bot/questions/" + question_id + "/follow-up"
        self.assertEqual(
            (await self.http.put(path, json={"needs_follow_up": True})).status_code, 200
        )
        self.actor = self.other
        self.assertEqual(
            (await self.http.put(path, json={"needs_follow_up": True})).status_code, 404
        )

    async def test_export_analytics_exclude_expired_and_other_owners(self):
        async with self.sessions.begin() as db:
            db.add_all(
                [
                    VisitorQuestion(
                        bot_id=self.bot_id,
                        question="=malicious formula",
                        answered=False,
                        needs_follow_up=True,
                    ),
                    VisitorQuestion(
                        bot_id=self.bot_id,
                        question="old question",
                        answered=False,
                        created_at=datetime.now(UTC) - timedelta(days=8),
                    ),
                    VisitorLead(
                        bot_id=self.bot_id,
                        session_hash="one",
                        name="+formula",
                        email="customer@example.com",
                        consented_at=datetime.now(UTC),
                    ),
                    VisitorLead(
                        bot_id=self.bot_id,
                        session_hash="old",
                        name="expired",
                        consented_at=datetime.now(UTC),
                        created_at=datetime.now(UTC) - timedelta(days=8),
                    ),
                ]
            )
        exported = await self.http.get("/api/v1/bot/inquiries.csv")
        self.assertEqual(exported.status_code, 200)
        self.assertIn("'=malicious formula", exported.text)
        self.assertIn("'+formula", exported.text)
        self.assertNotIn("old question", exported.text)
        self.assertNotIn("expired", exported.text)
        lead_export = await self.http.get("/api/v1/bot/inquiries.csv?scope=leads")
        self.assertEqual(lead_export.status_code, 200)
        self.assertNotIn("malicious formula", lead_export.text)
        self.assertIn("'+formula", lead_export.text)
        self.assertIn("folio-leads.csv", lead_export.headers["content-disposition"])
        invalid = await self.http.get("/api/v1/bot/inquiries.csv?scope=unknown")
        self.assertEqual(invalid.status_code, 422)

        data = (await self.http.get("/api/v1/business/insights")).json()
        self.assertEqual(data["recorded_questions"], 1)
        self.assertEqual(data["leads"], 1)
        self.assertEqual(data["needs_follow_up"], 1)
        self.actor = self.other
        self.assertNotIn(
            "malicious", (await self.http.get("/api/v1/bot/inquiries.csv")).text
        )
        self.assertEqual(
            (await self.http.get("/api/v1/business/insights")).json()["leads"], 0
        )

    async def test_contacts_require_explicit_publish_and_valid_profile(self):
        path = "/api/v1/business/follow-up"
        self.assertEqual((await self.http.get(path)).json()["contacts"], {})
        self.assertEqual(
            (
                await self.http.put(
                    path, json={"capture_leads": False, "show_contacts": True}
                )
            ).status_code,
            422,
        )
        await self.http.put(
            "/api/v1/business",
            json={
                "name": "Admissions office",
                "industry": "admissions",
                "languages": ["en"],
                "phone": "03001234567",
            },
        )
        self.assertEqual((await self.http.get(path)).json()["contacts"], {})
        result = await self.http.put(
            path, json={"capture_leads": False, "show_contacts": True}
        )
        self.assertEqual(result.json()["contacts"], {"phone": "+923001234567"})
        self.assertEqual(
            (
                await self.http.put(
                    path, json={"capture_leads": False, "show_contacts": False}
                )
            ).json()["contacts"],
            {},
        )

    def test_csv_formula_guard(self):
        for value in ("=1+1", " +cmd", "-1", "@function", "\ttext", "\rtext"):
            with self.subTest(value=value):
                self.assertTrue(csv_cell(value).startswith("'"))

    def test_lead_fields_normalize_and_reject_invalid_contacts(self):
        from pydantic import ValidationError

        from app.api.routers.followup import LeadInput

        base = {
            "slug": "s" * 43,
            "session": "t" * 43,
            "name": "  Prospective customer  ",
            "consent": True,
        }
        lead = LeadInput(**base, phone=" 0300 1234567 ", email=" ", message=" ")
        self.assertEqual(lead.name, "Prospective customer")
        self.assertEqual(lead.phone, "+923001234567")
        self.assertIsNone(lead.email)
        self.assertIsNone(lead.message)
        for changes in (
            {"email": " ", "phone": " "},
            {"email": "not an email"},
            {"phone": "javascript:alert(1)"},
            {"email": "person@example.com", "message": "bad\x00text"},
            {"email": "person@example.com", "name": "bad\nname"},
            {"email": "person@example.com", "consent": False},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                LeadInput(**{**base, **changes})

    async def test_owner_form_required_answers_revision_and_exports(self):
        channel = await self.published_session()
        settings_path = "/api/v1/business/follow-up"
        settings = (await self.http.get(settings_path)).json()
        form = settings["lead_form"]
        form.update(
            {
                "heading": "Ask admissions to contact me",
                "name": "hidden",
                "email": "hidden",
                "phone": "required",
                "message": "hidden",
                "questions": [
                    {
                        "id": "course",
                        "label": "Course interest",
                        "kind": "choice",
                        "required": True,
                        "options": ["Engineering", "Business"],
                    }
                ],
            }
        )
        result = await self.http.put(
            settings_path,
            json={"capture_leads": True, "show_contacts": False, "lead_form": form},
        )
        self.assertEqual(result.status_code, 200, result.text)
        revision = result.json()["lead_form"]["revision"]
        self.assertNotEqual(revision, form["revision"])
        payload = {
            **channel,
            "phone": "03001234567",
            "consent": True,
            "form_revision": revision,
            "answers": {"course": "Engineering"},
        }
        for change in (
            {"answers": {}},
            {"answers": {"course": "Invented"}},
            {"answers": {"unknown": "data"}},
            {"name": "Hidden value"},
            {"phone": None, "email": "person@example.com"},
        ):
            with self.subTest(change=change):
                rejected = await self.http.post(
                    "/api/v1/hosted/leads", json={**payload, **change}
                )
                self.assertEqual(rejected.status_code, 422, rejected.text)
        stale = await self.http.post(
            "/api/v1/hosted/leads", json={**payload, "form_revision": form["revision"]}
        )
        self.assertEqual(stale.status_code, 409)
        response = await self.http.post("/api/v1/hosted/leads", json=payload)
        self.assertEqual(response.status_code, 201, response.text)
        lead = (await self.http.get("/api/v1/bot/leads")).json()[0]
        self.assertEqual(lead["name"], "")
        self.assertEqual(
            lead["answers"],
            [{"id": "course", "label": "Course interest", "answer": "Engineering"}],
        )
        exported = await self.http.get("/api/v1/bot/inquiries.csv")
        self.assertIn("Course interest: Engineering", exported.text)
        self.actor = self.other
        self.assertEqual(
            (await self.http.get(settings_path)).json()["lead_form"]["questions"], []
        )
        self.assertNotIn(
            "Engineering", (await self.http.get("/api/v1/bot/inquiries.csv")).text
        )

    async def test_owner_form_rejects_no_contact_and_preserves_old_client_settings(
        self,
    ):
        path = "/api/v1/business/follow-up"
        initial = (await self.http.get(path)).json()["lead_form"]
        hidden = {**initial, "email": "hidden", "phone": "hidden"}
        response = await self.http.put(
            path,
            json={"capture_leads": False, "show_contacts": False, "lead_form": hidden},
        )
        self.assertEqual(response.status_code, 422)
        custom = {**initial, "heading": "Contact admissions"}
        result = await self.http.put(
            path,
            json={"capture_leads": False, "show_contacts": False, "lead_form": custom},
        )
        self.assertEqual(result.status_code, 200, result.text)
        old_client = await self.http.put(
            path, json={"capture_leads": False, "show_contacts": False}
        )
        self.assertEqual(
            old_client.json()["lead_form"]["heading"], "Contact admissions"
        )
        stale_owner = await self.http.put(
            path,
            json={"capture_leads": False, "show_contacts": False, "lead_form": custom},
        )
        self.assertEqual(stale_owner.status_code, 409)

    async def test_widget_origin_is_validated_and_exported(self):
        from app.models import Bot

        await self.published_session()
        async with self.sessions.begin() as db:
            bot = await db.get(Bot, self.bot_id)
            bot.widget_enabled = True
            bot.allowed_domain = "https://school.example.com"
            public_id = bot.public_id
        async with self.sessions() as db:
            target = await public_target(
                db, public_id, widget_origin="https://school.example.com"
            )
            token = await open_session(target)
        payload = {
            "widget_id": str(public_id),
            "origin": "https://school.example.com",
            "session": token,
            "name": "Visitor",
            "email": "visitor@example.com",
            "consent": True,
            "source_channel": "hosted",
        }
        bad = await self.http.post(
            "/api/v1/hosted/leads", json={**payload, "origin": "https://evil.example"}
        )
        self.assertEqual(bad.status_code, 404)
        captured = await self.http.post("/api/v1/hosted/leads", json=payload)
        self.assertEqual(captured.status_code, 201, captured.text)
        rows = (await self.http.get("/api/v1/bot/leads")).json()
        self.assertEqual(rows[0]["source_channel"], "widget")
        self.assertEqual(rows[0]["source_origin"], "https://school.example.com")
        exported = await self.http.get("/api/v1/bot/inquiries.csv?scope=leads")
        self.assertIn("Capture channel", exported.text)
        self.assertIn("https://school.example.com", exported.text)
        self.actor = self.other
        self.assertEqual((await self.http.get("/api/v1/bot/leads")).json(), [])
        self.assertNotIn(
            "school.example.com",
            (await self.http.get("/api/v1/bot/inquiries.csv?scope=leads")).text,
        )

    async def test_historical_inquiry_origin_remains_unknown(self):
        async with self.sessions.begin() as db:
            db.add(
                VisitorLead(
                    bot_id=self.bot_id,
                    session_hash="historical-origin",
                    name="Existing visitor",
                    email="existing@example.com",
                    consented_at=datetime.now(UTC),
                )
            )
        rows = (await self.http.get("/api/v1/bot/leads")).json()
        self.assertIsNone(rows[0]["source_channel"])
        self.assertIsNone(rows[0]["source_origin"])
