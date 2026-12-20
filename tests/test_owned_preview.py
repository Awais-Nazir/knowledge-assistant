import base64
import json
import os
import secrets
from unittest import IsolatedAsyncioTestCase, TestCase, skipUnless
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.routers import owned_mfa_preview
from app.api.routers import owned_preview as preview
from app.core.config import settings
from app.models.owned_auth import AuthTransaction, UserMfa
from app.models.user import User
from app.services.owned_auth_crypto import AuthKeys
from app.services.owned_google_auth import GoogleAuth
from app.services.owned_google_provider import (
    GoogleConfig,
    GoogleIdentity,
    GoogleProvider,
)
from app.services.owned_sessions import csrf_proof

DB = os.environ.get("FOLIO_TEST_DATABASE_URL")
GATEWAY = "a" * 43


class KeyConfigurationTests(TestCase):
    def test_protected_key_configuration_and_redacted_failures(self):
        key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
        with patch.multiple(
            settings,
            OWNED_AUTH_KEYS_JSON=SecretStr(json.dumps({"v1": key})),
            OWNED_AUTH_ACTIVE_KEY_ID="v1",
            OWNED_AUTH_RATE_KEY=SecretStr(key),
        ):
            self.assertEqual(AuthKeys.from_settings(settings).active_id, "v1")
        with patch.multiple(
            settings, OWNED_AUTH_KEYS_JSON=SecretStr("bad-secret-value")
        ):
            with self.assertRaises(ValueError) as error:
                AuthKeys.from_settings(settings)
            self.assertNotIn("bad-secret-value", str(error.exception))


@skipUnless(DB, "Requires isolated PostgreSQL at f029")
class PreviewBoundaryTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine(DB)
        self.addAsyncCleanup(self.engine.dispose)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        keys = AuthKeys(
            "fixture", {"fixture": secrets.token_bytes(32)}, secrets.token_bytes(32)
        )
        self.email = f"{uuid4()}@gmail.com"
        provider = GoogleProvider(
            GoogleConfig(
                "fixture.apps.googleusercontent.com",
                "fixture",
                "https://app.saswares.com/api/auth/google/callback",
            )
        )
        provider.exchange = AsyncMock(
            return_value=GoogleIdentity(str(uuid4()), self.email, "Owner", True)
        )
        self.flow = GoogleAuth(self.sessions, keys, provider)
        self.enterContext(patch.object(preview, "flow", return_value=self.flow))
        self.enterContext(
            patch.multiple(
                settings,
                OWNED_AUTH_PREVIEW_ENABLED=True,
                OWNED_AUTH_BFF_SECRET=SecretStr(GATEWAY),
            )
        )
        app = FastAPI()
        app.include_router(preview.router, prefix="/api/v1")
        app.include_router(owned_mfa_preview.router, prefix="/api/v1")
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://api.example"
        )
        self.addAsyncCleanup(self.client.aclose)
        self.ids = []

    async def asyncTearDown(self):
        async with self.sessions.begin() as db:
            await db.execute(
                delete(AuthTransaction).where(AuthTransaction.id.in_(self.ids))
            )
            await db.execute(delete(User).where(User.email == self.email))

    async def call(self, **body):
        return await self.client.post(
            "/api/v1/owned-preview/google",
            json=body,
            headers={"x-folio-auth-gateway": GATEWAY},
        )

    async def start(self):
        result = await self.call(action="start")
        self.assertEqual(result.status_code, 200)
        data = result.json()
        from urllib.parse import parse_qs, urlsplit

        from app.services.owned_sessions import digest

        async with self.sessions() as db:
            row = await db.scalar(
                select(AuthTransaction).where(
                    AuthTransaction.token_digest
                    == digest(data["credential"], prefix="ft")
                )
            )
            self.ids.append(row.id)
        return data["credential"], parse_qs(urlsplit(data["url"]).query)["state"][0]

    async def login(self):
        credential, state = await self.start()
        response = await self.call(
            action="callback", credential=credential, state=state, code="fixture"
        )
        self.assertEqual(response.json()["status"], "signed_in")
        return response.json()["credential"]

    async def test_disabled_or_wrong_gateway_returns_404_before_parsing(self):
        for headers in [{}, {"x-folio-auth-gateway": "wrong"}]:
            result = await self.client.post(
                "/api/v1/owned-preview/google", content="invalid", headers=headers
            )
            self.assertEqual(result.status_code, 404)
        with patch.object(settings, "OWNED_AUTH_PREVIEW_ENABLED", False):
            self.assertEqual((await self.call(action="start")).status_code, 404)
        self.flow.provider.exchange.assert_not_called()

    async def test_validation_and_limits_never_echo_sensitive_input(self):
        for body in [
            dict(action="callback", credential="secret-data", unknown="secret-data"),
            dict(action="callback", code="secret-data" * 1000),
        ]:
            result = await self.call(**body)
            self.assertIn(result.status_code, [400, 413])
            self.assertNotIn("secret-data", result.text)

    async def test_real_service_cookie_credential_can_authenticate_and_revoke(self):
        token = await self.login()
        response = await self.call(action="session", credential=token)
        self.assertTrue(response.json()["authenticated"])
        self.assertEqual(response.json()["email"], self.email)
        self.assertNotIn(token, response.text)
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        self.assertEqual(
            (
                await self.call(action="logout", credential=token, proof="wrong")
            ).status_code,
            403,
        )
        self.assertTrue(
            (await self.call(action="session", credential=token)).json()[
                "authenticated"
            ]
        )
        self.assertEqual(
            (
                await self.call(
                    action="logout", credential=token, proof=csrf_proof(token)
                )
            ).status_code,
            200,
        )
        self.assertFalse(
            (await self.call(action="session", credential=token)).json()[
                "authenticated"
            ]
        )

    async def test_pending_and_mfa_transactions_cannot_issue_sessions(
        self,
    ):
        pending, _ = await self.start()
        self.assertFalse(
            (await self.call(action="session", credential=pending)).json()[
                "authenticated"
            ]
        )
        await self.login()
        async with self.sessions.begin() as db:
            owner = await db.scalar(select(User).where(User.email == self.email))
            db.add(UserMfa(user_id=owner.id, email_enabled=True, revision=1))
        pending, state = await self.start()
        result = await self.call(
            action="callback", credential=pending, state=state, code="fixture"
        )
        self.assertEqual(result.json()["status"], "mfa_required")
        self.assertTrue(result.json()["credential"].startswith("ft_"))

    async def test_runtime_failure_is_generic_without_secret_or_provider_details(self):
        with patch.object(
            preview, "flow", side_effect=ValueError("private-key-material")
        ):
            response = await self.call(action="start")
            self.assertEqual(response.status_code, 503)
            self.assertNotIn("private-key-material", response.text)

    async def test_mfa_gateway_checks_proof_and_renews_only_after_confirmed_factor(
        self,
    ):
        import pyotp

        token = await self.login()

        async def mfa_call(**data):
            return await self.client.post(
                "/api/v1/owned-preview/mfa",
                json=data,
                headers={"x-folio-auth-gateway": GATEWAY},
            )

        bad = await mfa_call(action="begin_totp", credential=token, proof="bad")
        self.assertEqual(bad.status_code, 403)
        begun = await mfa_call(
            action="begin_totp", credential=token, proof=csrf_proof(token)
        )
        self.assertTrue(begun.json()["ok"])
        setup = begun.json()
        confirmed = await mfa_call(
            action="confirm",
            method="totp",
            credential=token,
            proof=csrf_proof(token),
            enrollment=setup["credential"],
            code=pyotp.TOTP(setup["secret"]).now(),
        )
        self.assertTrue(confirmed.json()["ok"])
        self.assertEqual(len(confirmed.json()["recovery_codes"]), 10)
        self.assertFalse(
            (await self.call(action="session", credential=token)).json()[
                "authenticated"
            ]
        )
        fresh = confirmed.json()["credential"]
        self.assertTrue(
            (await self.call(action="session", credential=fresh)).json()[
                "authenticated"
            ]
        )
        pending, state = await self.start()
        result = await self.call(
            action="callback", credential=pending, state=state, code="fixture"
        )
        self.assertEqual(result.json()["status"], "mfa_required")
        self.assertEqual(result.json()["challenge"]["preferred"], "totp")
