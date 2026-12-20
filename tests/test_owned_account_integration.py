import os
import secrets
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.deps import get_current_user
from app.api.routers import owned_account as facade
from app.api.routers import owned_preview
from app.core.config import settings
from app.core.database import get_db
from app.core.exceptions import AuthenticationError
from app.models.owned_auth import AuthEmailOutbox, AuthSecurityEvent, AuthTransaction
from app.models.user import User
from app.services.owned_account import OwnedAccount
from app.services.owned_auth_crypto import AuthKeys
from app.services.owned_email_auth import EmailAuth
from app.services.owned_passwords import make_password
from app.services.owned_sessions import (
    authenticate_session,
    complete_sign_in,
    csrf_proof,
    digest,
)

DB = os.environ.get("FOLIO_TEST_DATABASE_URL")
PASSWORD = "a memorable phrase for the owner"


@skipUnless(DB, "Requires isolated PostgreSQL")
class ProductAuthTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine(DB)
        self.addAsyncCleanup(self.engine.dispose)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.keys = AuthKeys(
            "integration",
            {"integration": secrets.token_bytes(32)},
            secrets.token_bytes(32),
        )
        self.email = EmailAuth(self.keys)
        self.account = OwnedAccount(self.keys)
        self.now = datetime.now(UTC)
        self.address = str(uuid4()) + "@example.com"
        async with self.sessions.begin() as db:
            self.user = User(
                email=self.address,
                full_name="Integration Owner",
                hashed_password=await make_password(PASSWORD),
                email_verified_at=self.now,
                security_version=0,
            )
            db.add(self.user)
            await db.flush()
            grant = await self.email._primary_grant(db, self.user, "password", self.now)
            self.session = await complete_sign_in(db, grant.credential, now=self.now)
        self.patches = [
            patch.object(settings, "AUTH_PROVIDER", "owned"),
            patch.object(settings, "OWNED_AUTH_SEND_EMAIL", False),
            patch.object(settings, "OWNED_AUTH_BFF_SECRET", SecretStr("g" * 43)),
            patch.object(settings, "FRONTEND_URL", "https://app.saswares.com"),
            patch.object(
                owned_preview,
                "flow",
                lambda: SimpleNamespace(sessions=self.sessions, keys=self.keys),
            ),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)
        self.app = FastAPI()
        self.app.include_router(facade.router)

        async def db_session():
            async with self.sessions.begin() as db:
                yield db

        self.app.dependency_overrides[get_db] = db_session

        @self.app.get("/product")
        @self.app.post("/product")
        async def product(user=Depends(get_current_user)):
            return {"id": str(user.id)}

        @self.app.exception_handler(AuthenticationError)
        async def auth_error(request, error):
            from fastapi.responses import JSONResponse

            return JSONResponse({"message": "unauthorized"}, status_code=401)

        self.client = AsyncClient(
            transport=ASGITransport(app=self.app), base_url="https://test.invalid"
        )
        self.addAsyncCleanup(self.client.aclose)
        self.headers = {
            "x-folio-auth-gateway": "g" * 43,
            "Authorization": "Bearer " + self.session.credential,
        }

    async def asyncTearDown(self):
        async with self.sessions.begin() as db:
            await db.execute(delete(User).where(User.id == self.user.id))
            # This test's keyed admission namespaces cannot collide with other tests.
            for action, scopes in [
                ("mfa_sensitive_admission", ["user:" + str(self.user.id)]),
                ("email_admission", ["global", "ip:shared-mfa-preview"]),
            ]:
                await db.execute(
                    delete(AuthSecurityEvent).where(
                        AuthSecurityEvent.correlation_id.in_(
                            [self.keys.bucket(action + ":" + scope) for scope in scopes]
                        )
                    )
                )

    async def mail_code(self, tx):
        async with self.sessions() as db:
            row = await db.scalar(
                select(AuthTransaction).where(
                    AuthTransaction.token_digest == digest(tx.credential, prefix="ft")
                )
            )
            mail = await db.scalar(
                select(AuthEmailOutbox).where(
                    AuthEmailOutbox.transaction_id == row.id,
                    AuthEmailOutbox.template == "email_change",
                )
            )
            return self.keys.open(
                mail.payload_ciphertext,
                mail.payload_key_id,
                purpose="mail",
                row_id=mail.id,
            )["code"]

    async def test_product_requires_gateway_session_and_mutation_proof(self):
        self.assertEqual(
            (await self.client.get("/product", headers=self.headers)).status_code, 200
        )
        self.assertEqual(
            (
                await self.client.get(
                    "/product", headers={"Authorization": self.headers["Authorization"]}
                )
            ).status_code,
            401,
        )
        self.assertEqual(
            (await self.client.post("/product", headers=self.headers)).status_code, 401
        )
        headers = {
            **self.headers,
            "Origin": "https://app.saswares.com",
            "X-Folio-CSRF": csrf_proof(self.session.credential),
        }
        self.assertEqual(
            (await self.client.post("/product", headers=headers)).status_code, 200
        )
        headers["Origin"] = "https://evil.invalid"
        self.assertEqual(
            (await self.client.post("/product", headers=headers)).status_code, 401
        )

    async def test_verified_email_change_revokes_sessions_and_notifies_both_addresses(
        self,
    ):
        destination = str(uuid4()) + "@example.com"
        async with self.sessions.begin() as db:
            tx = await self.account.start_email_change(
                db, self.session.credential, destination, PASSWORD, now=self.now
            )
        code = await self.mail_code(tx)
        async with self.sessions.begin() as db:
            self.assertFalse(
                await self.account.confirm_email_change(
                    db, self.session.credential, tx.credential, "invalid", now=self.now
                )
            )
        async with self.sessions.begin() as db:
            self.assertTrue(
                await self.account.confirm_email_change(
                    db, self.session.credential, tx.credential, code, now=self.now
                )
            )
        async with self.sessions.begin() as db:
            with self.assertRaises(AuthenticationError):
                await authenticate_session(db, self.session.credential, now=self.now)
        async with self.sessions() as db:
            user = await db.get(User, self.user.id)
            self.assertEqual(user.email, destination)
            rows = (
                await db.scalars(
                    select(AuthEmailOutbox).where(
                        AuthEmailOutbox.user_id == user.id,
                        AuthEmailOutbox.template == "security_notice",
                    )
                )
            ).all()
            recipients = {
                self.keys.open(
                    row.payload_ciphertext,
                    row.payload_key_id,
                    purpose="mail",
                    row_id=row.id,
                )["email"]
                for row in rows
            }
            self.assertEqual(recipients, {self.address, destination})

    async def test_facade_current_user_and_logout_all(self):
        headers = {"x-folio-auth-gateway": "g" * 43}
        response = await self.client.post(
            "/owned-preview/account",
            headers=headers,
            json={"action": "session", "credential": self.session.credential},
        )
        self.assertEqual(response.json()["user"]["email"], self.address)
        response = await self.client.post(
            "/owned-preview/account",
            headers=headers,
            json={
                "action": "logout_all",
                "credential": self.session.credential,
                "proof": csrf_proof(self.session.credential),
            },
        )
        self.assertTrue(response.json()["ok"])
        self.assertEqual(
            (await self.client.get("/product", headers=self.headers)).status_code, 401
        )

    async def test_account_deletion_requires_password_and_disables_product_immediately(
        self,
    ):
        async with self.sessions.begin() as db:
            self.assertFalse(
                await self.account.delete_account(
                    db, self.session.credential, "wrong", now=self.now
                )
            )
        async with self.sessions.begin() as db:
            self.assertTrue(
                await self.account.delete_account(
                    db, self.session.credential, PASSWORD, now=self.now
                )
            )
        self.assertEqual(
            (await self.client.get("/product", headers=self.headers)).status_code, 401
        )
        async with self.sessions() as db:
            user = await db.get(User, self.user.id)
            self.assertFalse(user.is_active)
            self.assertIsNotNone(user.deletion_requested_at)

    async def test_upload_permission_is_file_bound_one_use_and_revocation_aware(self):
        from app.services.owned_uploads import OwnedUploads

        uploads = OwnedUploads(self.keys)
        async with self.sessions.begin() as db:
            permission = await uploads.issue(
                db, self.session.credential, "sample.txt", 17, False, now=self.now
            )
        async with self.sessions.begin() as db:
            with self.assertRaises(AuthenticationError):
                await uploads.consume(
                    db, permission, "other.txt", 17, False, now=self.now
                )
        async with self.sessions.begin() as db:
            user = await uploads.consume(
                db, permission, "sample.txt", 17, False, now=self.now
            )
            self.assertEqual(user.id, self.user.id)
        async with self.sessions.begin() as db:
            with self.assertRaises(AuthenticationError):
                await uploads.consume(
                    db, permission, "sample.txt", 17, False, now=self.now
                )
        async with self.sessions.begin() as db:
            permission = await uploads.issue(
                db, self.session.credential, "next.txt", 17, False, now=self.now
            )
        from app.services.owned_sessions import revoke_session

        async with self.sessions.begin() as db:
            await revoke_session(db, self.session.credential)
        async with self.sessions.begin() as db:
            with self.assertRaises(AuthenticationError):
                await uploads.consume(
                    db, permission, "next.txt", 17, False, now=self.now
                )
