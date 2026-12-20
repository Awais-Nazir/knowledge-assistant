import os
from datetime import UTC, datetime, timedelta
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.core.exceptions import AppException, AuthenticationError
from app.core.security import create_refresh_token
from app.main import app
from app.models.user import RefreshToken, User
from app.repositories.user_repo import refresh_token_repo
from app.schemas.auth import RefreshRequest
from app.services.auth_service import auth_service


class ApiPrivacyTests(IsolatedAsyncioTestCase):
    async def test_enabled_demo_withholds_unverified_provider_prose(self):
        async def generate(**kwargs):
            yield '{"status":"answered","answer":"Unsupported draft","evidence":[]}'

        with (
            patch.object(settings, "ENABLE_LIVE_PUBLIC_DEMO", True),
            patch("app.api.routers.public.rate_limit", new_callable=AsyncMock),
            patch("app.api.routers.public.get_llm") as model,
        ):
            model.return_value.generate.side_effect = generate
            response = await self.client.post(
                "/api/v1/demo", json={"message": "Is Sunday delivery available?"}
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn("sample documents", response.text)
        self.assertNotIn("Unsupported draft", response.text)

    @skipUnless(
        os.environ.get("FOLIO_TEST_DATABASE_URL"), "Requires isolated PostgreSQL"
    )
    async def test_refresh_storage_legacy_upgrade_and_revocation(self):
        engine = create_async_engine(os.environ["FOLIO_TEST_DATABASE_URL"])
        self.addAsyncCleanup(engine.dispose)
        async with async_sessionmaker(engine)() as db:
            user = User(
                email=f"{uuid4()}@example.org",
                full_name="Reader",
                hashed_password="fixture",
            )
            db.add(user)
            await db.flush()
            expires = datetime.now(UTC) + timedelta(minutes=10)
            first, second = (create_refresh_token(str(user.id)) for _ in range(2))
            self.assertNotEqual(first, second)
            stored = await refresh_token_repo.create_token(db, user.id, first, expires)
            legacy = RefreshToken(
                user_id=user.id,
                token=second,
                expires_at=expires,
                created_at=datetime.now(UTC),
            )
            db.add(legacy)
            await db.flush()
            self.assertNotEqual(stored.token, first)
            for token in (first, second):
                data = RefreshRequest(refresh_token=token)
                self.assertTrue((await auth_service.refresh(db, data)).access_token)
                await auth_service.logout(db, token)
                with self.assertRaises(AuthenticationError):
                    await auth_service.refresh(db, data)
            self.assertEqual(legacy.token, refresh_token_repo.fingerprint(second))

    async def asyncSetUp(self):
        self.enterContext(patch.object(settings, "AUTH_PROVIDER", "legacy"))
        self.client = await self.enterAsyncContext(
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
        )

    async def test_validation_preserves_field_feedback_without_credentials(self):
        password = "É" * 40 + "1"
        for route in ("login", "register"):
            with self.subTest(route=route):
                response = await self.client.post(
                    f"/api/v1/auth/{route}",
                    json={
                        "email": "reader@example.org",
                        "password": password,
                        "full_name": "Reader",
                    },
                )
                self.assertEqual(response.status_code, 422)
                self.assertEqual(response.headers["cache-control"], "no-store")
                self.assertEqual(response.headers["x-content-type-options"], "nosniff")
                detail = response.json()["detail"][0]
                self.assertEqual(detail["loc"][-1], "password")
                self.assertNotIn("input", detail)
                self.assertNotIn(password, response.text)

    async def test_login_and_register_stop_before_password_work_at_limit(self):
        for route in ("login", "register"):
            with (
                self.subTest(route=route),
                patch(
                    "app.api.routers.auth.rate_limit",
                    new=AsyncMock(side_effect=AppException("Too many requests", 429)),
                ),
                patch(
                    f"app.api.routers.auth.auth_service.{route}", new_callable=AsyncMock
                ) as service,
            ):
                response = await self.client.post(
                    f"/api/v1/auth/{route}",
                    json={
                        "email": "reader@example.org",
                        "password": "SyntheticWord1",
                        "full_name": "Reader",
                    },
                )
                self.assertEqual(response.status_code, 429)
                service.assert_not_awaited()
