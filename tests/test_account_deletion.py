import base64
import json
import os
from datetime import UTC, datetime, timedelta
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from svix.webhooks import Webhook

from app.api.deps import get_current_user
from app.core.config import settings
from app.core.database import get_db
from app.main import app
from app.models import Bot, Document, DocumentStatus, User
from app.services.account_deletion import purge_pending_account
from app.storage.local import LocalStorage

TEST_DB = os.environ.get("FOLIO_TEST_DATABASE_URL")


@skipUnless(TEST_DB, "Requires a migrated PostgreSQL test database")
class AccountDeletionTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine(TEST_DB)
        self.addAsyncCleanup(engine.dispose)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        self.owner_id, self.other_id = uuid4(), uuid4()
        self.subject = f"user_{self.owner_id}"
        self.storage = LocalStorage(self.enterContext(TemporaryDirectory()))
        self.enterContext(
            patch(
                "app.services.account_deletion.get_storage", return_value=self.storage
            )
        )
        self.secret = "whsec_" + base64.b64encode(b"f" * 32).decode()
        self.enterContext(
            patch.multiple(
                settings,
                AUTH_PROVIDER="clerk",
                CLERK_WEBHOOK_SIGNING_SECRET=SecretStr(self.secret),
            )
        )

        async with self.sessions.begin() as db:
            db.add_all(
                User(
                    id=user_id,
                    clerk_user_id=f"user_{user_id}",
                    email=f"{user_id}@example.com",
                    full_name="Synthetic owner",
                )
                for user_id in (self.owner_id, self.other_id)
            )
            await db.flush()
            bot = Bot(user_id=self.owner_id)
            self.path = await self.storage.save(b"test fixture", "owner/sample.pdf")
            document = Document(
                user_id=self.owner_id,
                filename="sample.pdf",
                original_name="sample.pdf",
                mime_type="application/pdf",
                file_size=12,
                storage_path=self.path,
                status=DocumentStatus.READY,
            )
            db.add_all([bot, document])
            await db.flush()
            self.bot_id, self.document_id = bot.id, document.id

        self.addAsyncCleanup(self.remove_fixtures)

        async def get_test_db():
            async with self.sessions.begin() as db:
                yield db

        async def get_test_owner():
            async with self.sessions() as db:
                return await db.get(User, self.owner_id)

        for key, value in ((get_db, get_test_db), (get_current_user, get_test_owner)):
            app.dependency_overrides[key] = value
            self.addCleanup(app.dependency_overrides.pop, key)
        self.http = await self.enterAsyncContext(
            AsyncClient(transport=ASGITransport(app=app), base_url="http://folio.test")
        )

    async def remove_fixtures(self):
        async with self.sessions.begin() as db:
            await db.execute(
                delete(User).where(User.id.in_((self.owner_id, self.other_id)))
            )

    async def assert_purged(self):
        async with self.sessions() as db:
            self.assertIsNone(await db.get(User, self.owner_id))
            self.assertIsNone(await db.get(Document, self.document_id))
            self.assertIsNone(await db.get(Bot, self.bot_id))
            self.assertTrue((await db.get(User, self.other_id)).is_active)
        self.assertFalse((self.storage.base_dir / self.path).exists())

    async def test_self_deletion_disables_account_and_retries_storage_failure(self):
        url = "/api/v1/account/deletion"
        self.assertEqual(
            (await self.http.post(url, json={"confirmation": "no"})).status_code, 422
        )
        self.assertEqual(
            (await self.http.post(url, json={"confirmation": "DELETE"})).status_code,
            202,
        )
        async with self.sessions() as db:
            owner = await db.get(User, self.owner_id)
            self.assertFalse(owner.is_active)
            self.assertIsNotNone(owner.deletion_requested_at)

        with patch("app.services.account_deletion.clerk_client") as clerk:
            delete_user = clerk.return_value.users.delete_async = AsyncMock(
                return_value=type(
                    "Deleted", (), {"deleted": True, "id": self.subject}
                )()
            )
            with patch.object(
                self.storage, "delete", side_effect=OSError("Synthetic disk error")
            ):
                with self.assertRaises(OSError):
                    async with self.sessions.begin() as db:
                        await purge_pending_account(db, self.owner_id)
            async with self.sessions.begin() as db:
                await purge_pending_account(db, self.owner_id)
        self.assertEqual(delete_user.await_count, 2)
        await self.assert_purged()

    async def test_clerk_webhook_checks_signature_age_and_idempotence(self):
        url = "/api/v1/webhooks/clerk"
        body = json.dumps({"type": "user.deleted", "data": {"id": self.subject}})

        def signed(timestamp):
            message_id = "msg_fixture"
            return {
                "svix-id": message_id,
                "svix-timestamp": str(int(timestamp.timestamp())),
                "svix-signature": Webhook(self.secret).sign(
                    message_id, timestamp, body
                ),
            }

        now = datetime.now(UTC)
        self.assertEqual((await self.http.post(url, content=body)).status_code, 400)
        self.assertEqual(
            (
                await self.http.post(
                    url, content=body, headers=signed(now - timedelta(hours=1))
                )
            ).status_code,
            400,
        )
        async with self.sessions() as db:
            self.assertTrue((await db.get(User, self.owner_id)).is_active)
        for _ in range(2):
            response = await self.http.post(url, content=body, headers=signed(now))
            self.assertEqual(response.status_code, 204, response.text)
        with patch("app.services.account_deletion.clerk_client") as clerk:
            async with self.sessions.begin() as db:
                await purge_pending_account(db, self.owner_id)
            clerk.assert_not_called()
        self.assertEqual(
            (await self.http.post(url, content=body, headers=signed(now))).status_code,
            204,
        )
        await self.assert_purged()
