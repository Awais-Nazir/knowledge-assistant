import asyncio
import os
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import jwt
from clerk_backend_api import authenticate_request_async
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.core.database import get_db
from app.main import app
from app.models import Bot, User

TEST_DATABASE_URL = os.environ.get("FOLIO_TEST_DATABASE_URL")
TEST_ISSUER = "https://clerk.folio.example.com"
TEST_ORIGIN = "http://localhost:3000"


@skipUnless(TEST_DATABASE_URL, "Requires a migrated PostgreSQL test database")
class ClerkAuthTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine(TEST_DATABASE_URL)
        self.addAsyncCleanup(self.engine.dispose)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.subject = f"user_{uuid4().hex}"
        self.email = f"{uuid4().hex}@example.com"
        self.addAsyncCleanup(self.delete_fixture)
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public_key = (
            self.key.public_key()
            .public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            .decode()
        )

        async def verify(request, options):
            return await authenticate_request_async(
                request, replace(options, jwt_key=public_key)
            )

        async def override_db():
            async with self.sessions() as session:
                yield session
                await session.commit()

        app.dependency_overrides[get_db] = override_db
        self.addCleanup(app.dependency_overrides.pop, get_db)
        profile = SimpleNamespace(
            id=self.subject,
            primary_email_address_id="email_primary",
            email_addresses=[
                SimpleNamespace(
                    id="email_primary",
                    email_address=self.email,
                    verification=SimpleNamespace(status="verified"),
                )
            ],
            banned=False,
            locked=False,
            deprovisioned=False,
            first_name="Folio",
            last_name="Test",
        )
        self.get_profile = AsyncMock(return_value=profile)
        client = SimpleNamespace(
            authenticate_request_async=verify,
            users=SimpleNamespace(get_async=self.get_profile),
        )
        self.enterContext(
            patch("app.services.clerk_auth.clerk_client", return_value=client)
        )
        self.enterContext(
            patch.multiple(
                settings,
                AUTH_PROVIDER="clerk",
                CLERK_ISSUER_URL=TEST_ISSUER,
                CLERK_AUTHORIZED_PARTIES=TEST_ORIGIN,
            )
        )
        self.http = await self.enterAsyncContext(
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test.local")
        )

    async def delete_fixture(self):
        async with self.sessions.begin() as session:
            await session.execute(delete(User).where(User.email == self.email))

    def token(self, **overrides):
        now = int(datetime.now(UTC).timestamp())
        return jwt.encode(
            {
                "iss": TEST_ISSUER,
                "azp": TEST_ORIGIN,
                "sub": self.subject,
                "sid": "sess_fixture",
                "iat": now,
                "nbf": now - 1,
                "exp": now + 60,
                **overrides,
            },
            self.key,
            algorithm="RS256",
        )

    async def me(self, *, time_zone=None, **claims):
        headers = {"Authorization": f"Bearer {self.token(**claims)}"}
        if time_zone is not None:
            headers["X-Folio-Time-Zone"] = time_zone
        return await self.http.get(
            "/api/v1/auth/me",
            headers=headers,
        )

    async def test_parallel_first_sign_ins_provision_one_owner_and_one_draft_bot(self):
        responses = await asyncio.gather(self.me(), self.me(), self.me())
        self.assertEqual([response.status_code for response in responses], [200] * 3)
        self.assertEqual(len({response.json()["id"] for response in responses}), 1)

        async with self.sessions() as session:
            owner = await session.scalar(
                select(User).where(User.clerk_user_id == self.subject)
            )
            self.assertIsNone(owner.hashed_password)
            self.assertEqual(
                await session.scalar(
                    select(func.count()).select_from(Bot).where(Bot.user_id == owner.id)
                ),
                1,
            )

    async def test_existing_utc_workspace_detects_valid_time_zone_once(self):
        self.assertEqual((await self.me()).status_code, 200)
        self.assertEqual((await self.me(time_zone="invalid/timezone")).status_code, 200)
        responses = await asyncio.gather(
            self.me(time_zone="Asia/Karachi"), self.me(time_zone="Asia/Karachi")
        )
        self.assertEqual([response.status_code for response in responses], [200, 200])
        self.assertEqual((await self.me(time_zone="America/New_York")).status_code, 200)
        self.assertEqual(
            (
                await self.http.patch(
                    "/api/v1/usage/time-zone", json={"time_zone": "UTC"}
                )
            ).status_code,
            404,
        )
        async with self.sessions() as session:
            owner = await session.scalar(
                select(User).where(User.clerk_user_id == self.subject)
            )
            self.assertEqual(owner.time_zone, "Asia/Karachi")
            self.assertTrue(owner.time_zone_detected)

    async def test_rejects_issuer_origin_pending_expired_and_legacy_sign_in(self):
        for claims in (
            {"iss": "https://wrong.example.com"},
            {"azp": "https://wrong.example.com"},
            {"sts": "pending"},
            {"exp": 100},
        ):
            with self.subTest(claims=claims):
                self.assertEqual((await self.me(**claims)).status_code, 401)
        self.get_profile.assert_not_awaited()
        self.assertEqual((await self.http.post("/api/v1/auth/login")).status_code, 404)

    async def test_verified_email_does_not_take_over_a_legacy_account(self):
        async with self.sessions.begin() as session:
            session.add(
                User(
                    email=self.email,
                    full_name="Legacy owner",
                    hashed_password="fixture",
                )
            )
        response = await self.me()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error_code"], "CLERK_ACCOUNT_LINK_REQUIRED")
