import asyncio
import base64
import hashlib
import os
import secrets
from datetime import UTC, datetime, timedelta
from unittest import IsolatedAsyncioTestCase, TestCase, skipUnless
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
from joserfc import jwt
from joserfc.jwk import OctKey, RSAKey
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.exceptions import AuthenticationError
from app.models.owned_auth import (
    AuthIdentity,
    AuthSecurityEvent,
    AuthTransaction,
    UserMfa,
)
from app.models.user import User
from app.services.owned_auth_crypto import AuthKeys
from app.services.owned_email_auth import EmailAuth
from app.services.owned_google_auth import GoogleAuth
from app.services.owned_google_provider import (
    AUTHORIZE,
    ISSUER,
    JWKS_ENDPOINT,
    TOKEN_ENDPOINT,
    GoogleConfig,
    GoogleIdentity,
    GoogleProvider,
    GoogleUnavailable,
)
from app.services.owned_passwords import make_password
from app.services.owned_sessions import authenticate_session, complete_sign_in, digest

DB = os.environ.get("FOLIO_TEST_DATABASE_URL")
CLIENT = "fixture.apps.googleusercontent.com"
CALLBACK = "https://app.saswares.com/api/auth/google/callback"
PASSWORD = "a correct horse battery staple"


class ConfigurationTests(TestCase):
    def test_only_server_configured_callback_and_secret_is_redacted(self):
        config = GoogleConfig(CLIENT, "fixture-secret", CALLBACK)
        self.assertNotIn("fixture-secret", repr(config))
        for callback in [
            "http://app.saswares.com/api/auth/google/callback",
            CALLBACK + "?next=evil",
            "https://user:pass@app.saswares.com/api/auth/google/callback",
            "https://app.saswares.com/callback",
        ]:
            with self.subTest(callback=callback), self.assertRaises(ValueError):
                GoogleConfig(CLIENT, "fixture-secret", callback)
        GoogleConfig(
            CLIENT, "fixture", "http://localhost:3101/api/auth/google/callback", False
        )


class GoogleProtocolTests(IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = RSAKey.generate_key(parameters={"kid": "fixture-key"})

    async def asyncSetUp(self):
        self.now = int(datetime.now(UTC).timestamp())
        self.claims = {
            "iss": ISSUER,
            "sub": "google-subject-1",
            "aud": CLIENT,
            "iat": self.now,
            "exp": self.now + 3600,
            "nonce": "expected-nonce",
            "email": "fixture@gmail.com",
            "email_verified": True,
            "name": "Fixture Owner",
        }
        self.header = {"alg": "RS256", "kid": "fixture-key"}
        self.signing_key = self.key
        self.requests = []
        self.token_status = 200
        self.jwks_status = 200
        self.provider = GoogleProvider(
            GoogleConfig(CLIENT, "fixture-secret", CALLBACK),
            transport=httpx.MockTransport(self.request),
        )

    def request(self, request):
        self.requests.append(request)
        if str(request.url) == TOKEN_ENDPOINT:
            encoded = jwt.encode(
                self.header,
                self.claims,
                self.signing_key,
                algorithms=[self.header["alg"]],
            )
            return httpx.Response(
                self.token_status,
                json={
                    "id_token": encoded,
                    "access_token": "fixture-access",
                    "token_type": "Bearer",
                },
            )
        self.assertEqual(str(request.url), JWKS_ENDPOINT)
        return httpx.Response(self.jwks_status, json={"keys": [self.key.as_dict()]})

    async def exchange(self):
        return await self.provider.exchange(
            code="fixture-code", verifier="v" * 43, nonce="expected-nonce", now=self.now
        )

    async def test_authorization_and_signed_token_contract(self):
        url = self.provider.authorization_url(
            state="s" * 43, nonce="n" * 43, verifier="v" * 43
        )
        parsed = urlsplit(url)
        self.assertEqual(parsed.scheme + "://" + parsed.netloc + parsed.path, AUTHORIZE)
        query = parse_qs(parsed.query)
        self.assertEqual(query["redirect_uri"], [CALLBACK])
        self.assertEqual(query["scope"], ["openid email profile"])
        self.assertEqual(query["response_type"], ["code"])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(("v" * 43).encode()).digest())
            .decode()
            .rstrip("=")
        )
        self.assertEqual(query["code_challenge"], [challenge])
        self.assertNotIn("fixture-secret", url)
        identity = await self.exchange()
        self.assertEqual(identity.subject, "google-subject-1")
        self.assertTrue(identity.authoritative_email)
        body = parse_qs(self.requests[0].content.decode())
        self.assertEqual(body["redirect_uri"], [CALLBACK])
        self.assertEqual(body["code_verifier"], ["v" * 43])
        self.assertEqual(body["client_secret"], ["fixture-secret"])

    async def test_claim_forgery_expiry_and_nonce_fail_closed(self):
        changes = [
            {"iss": "https://attacker.example"},
            {"aud": "other-client"},
            {"azp": "other-client"},
            {"nonce": "wrong"},
            {"email_verified": False},
            {"email_verified": "true"},
            {"sub": 123},
            {"email": "invalid"},
            {"exp": self.now - 60},
            {"iat": self.now + 60},
            {"iat": self.now - 3600},
            {"exp": True},
            {"at_hash": "wrong"},
            {"aud": [CLIENT, "other-client"]},
        ]
        original = dict(self.claims)
        for change in changes:
            with self.subTest(claim=list(change)):
                self.claims = original | change
                with self.assertRaises(GoogleUnavailable) as failure:
                    await self.exchange()
                self.assertNotIn("fixture-secret", str(failure.exception))
        self.claims = original
        del self.claims["nonce"]
        with self.assertRaises(GoogleUnavailable):
            await self.exchange()

    async def test_wrong_signature_and_symmetric_algorithm_are_rejected(self):
        self.signing_key = RSAKey.generate_key(parameters={"kid": "fixture-key"})
        with self.assertRaises(GoogleUnavailable):
            await self.exchange()
        self.header["alg"] = "HS256"
        self.signing_key = OctKey.import_key("not-a-real-key-with-at-least-32-bytes")
        with self.assertRaises(GoogleUnavailable):
            await self.exchange()

    async def test_email_authority_and_multi_audience_validation(self):
        self.claims.update(
            email="owner@business.example", aud=[CLIENT, "other"], azp=CLIENT
        )
        identity = await self.exchange()
        self.assertFalse(identity.authoritative_email)
        self.claims["hd"] = "business.example"
        self.assertTrue((await self.exchange()).authoritative_email)
        self.claims["iss"] = "accounts.google.com"
        self.assertEqual((await self.exchange()).subject, "google-subject-1")

    async def test_provider_errors_are_redacted_and_not_retried(self):
        self.token_status = 503
        with self.assertRaises(GoogleUnavailable):
            await self.exchange()
        self.assertEqual(len(self.requests), 1)
        self.token_status, self.jwks_status = 200, 503
        with self.assertRaises(GoogleUnavailable):
            await self.exchange()


@skipUnless(DB, "Requires isolated PostgreSQL at f029")
class GoogleLifecycleTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine(DB)
        self.addAsyncCleanup(self.engine.dispose)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.keys = AuthKeys(
            "fixture", {"fixture": secrets.token_bytes(32)}, secrets.token_bytes(32)
        )
        self.provider = GoogleProvider(GoogleConfig(CLIENT, "fixture-secret", CALLBACK))
        self.subject = "fixture-" + str(uuid4())
        self.email = str(uuid4()) + "@gmail.com"
        self.identity = GoogleIdentity(self.subject, self.email, "Fixture Owner", True)
        self.provider.exchange = AsyncMock(return_value=self.identity)
        self.auth = GoogleAuth(self.sessions, self.keys, self.provider)
        self.tx_ids, self.user_ids = [], []

    async def asyncTearDown(self):
        async with self.sessions.begin() as db:
            await db.execute(
                delete(AuthTransaction).where(AuthTransaction.id.in_(self.tx_ids))
            )
            await db.execute(
                delete(User).where(
                    (User.email == self.email) | User.id.in_(self.user_ids)
                )
            )
            await db.execute(
                delete(AuthSecurityEvent).where(
                    AuthSecurityEvent.correlation_id.in_(
                        [
                            self.keys.bucket("google_admission:global"),
                            self.keys.bucket("google_admission:ip:192.0.2.1"),
                        ]
                    )
                )
            )

    async def start(self, **kwargs):
        started = await self.auth.start(client_ip="192.0.2.1", **kwargs)
        self.assertIsNotNone(started)
        async with self.sessions() as db:
            tx = await db.scalar(
                select(AuthTransaction).where(
                    AuthTransaction.token_digest
                    == digest(started.browser_credential, prefix="ft")
                )
            )
            self.tx_ids.append(tx.id)
        state = parse_qs(urlsplit(started.authorization_url).query)["state"][0]
        return started, state

    async def login(self):
        started, state = await self.start()
        result = await self.auth.callback(
            started.browser_credential, state=state, code="fixture-code"
        )
        self.assertEqual(result.status, "sign_in")
        async with self.sessions.begin() as db:
            session = await complete_sign_in(db, result.sign_in.credential)
            owner = await authenticate_session(db, session.credential)
            self.user_ids.append(owner.id)
        return owner.id, session

    async def owner_session(self, *, password=True):
        async with self.sessions.begin() as db:
            user = User(
                email="owner-" + str(uuid4()) + "@example.com",
                full_name="Owner",
                email_verified_at=datetime.now(UTC),
                security_version=0,
                hashed_password=await make_password(PASSWORD) if password else None,
            )
            db.add(user)
            await db.flush()
            self.user_ids.append(user.id)
            grant = await EmailAuth(self.keys)._primary_grant(
                db, user, "email_code", datetime.now(UTC)
            )
            session = await complete_sign_in(db, grant.credential)
            return user.id, session

    async def test_new_google_user_existing_identity_and_no_email_overwrite(self):
        owner, _ = await self.login()
        self.provider.exchange.return_value = GoogleIdentity(
            self.subject, "changed@external.example", "Changed", False
        )
        other, _ = await self.login()
        self.assertEqual(owner, other)
        async with self.sessions() as db:
            user = await db.get(User, owner)
            self.assertEqual(user.email, self.email)
            self.assertIsNone(user.hashed_password)

    async def test_state_browser_binding_expiry_and_cancellation(self):
        started, state = await self.start()
        bad = await self.auth.callback(
            started.browser_credential, state="wrong", code="fixture"
        )
        self.assertEqual(bad.status, "failed")
        self.provider.exchange.assert_not_called()
        cancelled = await self.auth.callback(
            started.browser_credential, state=state, error="access_denied"
        )
        self.assertEqual(cancelled.status, "cancelled")
        replay = await self.auth.callback(
            started.browser_credential, state=state, code="fixture"
        )
        self.assertEqual(replay.status, "failed")
        started, state = await self.start()
        from app.services.owned_sessions import new_credential

        wrong_browser = await self.auth.callback(
            new_credential("ft"), state=state, code="fixture"
        )
        self.assertEqual(wrong_browser.status, "failed")
        expired = await self.auth.callback(
            started.browser_credential,
            state=state,
            code="fixture",
            now=datetime.now(UTC) + timedelta(minutes=6),
        )
        self.assertEqual(expired.status, "failed")
        self.provider.exchange.assert_not_called()

    async def test_concurrent_callbacks_exchange_once_and_scrub_context(self):
        started, state = await self.start()
        results = await asyncio.gather(
            *[
                self.auth.callback(
                    started.browser_credential, state=state, code="fixture"
                )
                for _ in range(2)
            ]
        )
        self.assertEqual(sum(r.status == "sign_in" for r in results), 1)
        self.provider.exchange.assert_awaited_once()
        async with self.sessions() as db:
            tx = await db.get(AuthTransaction, self.tx_ids[0])
            self.assertIsNotNone(tx.consumed_at)
            self.assertIsNone(tx.context_ciphertext)

    async def test_existing_email_cannot_be_automatically_linked(self):
        async with self.sessions.begin() as db:
            user = User(
                email=self.email,
                full_name="Existing",
                email_verified_at=datetime.now(UTC),
            )
            db.add(user)
        started, state = await self.start()
        result = await self.auth.callback(
            started.browser_credential, state=state, code="fixture"
        )
        self.assertEqual(result.status, "link_required")
        async with self.sessions() as db:
            self.assertIsNone(
                await db.scalar(
                    select(AuthIdentity).where(AuthIdentity.subject == self.subject)
                )
            )

    async def test_non_authoritative_email_needs_separate_verification(self):
        self.provider.exchange.return_value = GoogleIdentity(
            self.subject, "owner@external.example", "Fixture", False
        )
        started, state = await self.start()
        result = await self.auth.callback(
            started.browser_credential, state=state, code="fixture"
        )
        self.assertEqual(result.status, "email_verification_required")
        async with self.sessions() as db:
            self.assertIsNone(
                await db.scalar(
                    select(AuthIdentity).where(AuthIdentity.subject == self.subject)
                )
            )

    async def test_google_first_factor_cannot_bypass_mfa(self):
        owner, _ = await self.login()
        async with self.sessions.begin() as db:
            db.add(UserMfa(user_id=owner, email_enabled=True, revision=1))
        started, state = await self.start()
        result = await self.auth.callback(
            started.browser_credential, state=state, code="fixture"
        )
        self.assertEqual(result.status, "sign_in")
        async with self.sessions.begin() as db:
            with self.assertRaises(AuthenticationError):
                await complete_sign_in(db, result.sign_in.credential)

    async def test_explicit_link_requires_same_recent_session_and_revokes_sessions(
        self,
    ):
        owner, session = await self.owner_session()
        started, state = await self.start(
            mode="link", session_credential=session.credential
        )
        result = await self.auth.callback(
            started.browser_credential,
            state=state,
            code="fixture",
            session_credential=session.credential,
        )
        self.assertEqual(result.status, "linked")
        async with self.sessions.begin() as db:
            identity = await db.scalar(
                select(AuthIdentity).where(AuthIdentity.subject == self.subject)
            )
            self.assertEqual(identity.user_id, owner)
            with self.assertRaises(AuthenticationError):
                await authenticate_session(db, session.credential)

    async def test_link_cannot_transfer_another_users_identity(self):
        original, _ = await self.login()
        other, session = await self.owner_session()
        started, state = await self.start(
            mode="link", session_credential=session.credential
        )
        result = await self.auth.callback(
            started.browser_credential,
            state=state,
            code="fixture",
            session_credential=session.credential,
        )
        self.assertEqual(result.status, "identity_in_use")
        async with self.sessions() as db:
            identity = await db.scalar(
                select(AuthIdentity).where(AuthIdentity.subject == self.subject)
            )
            self.assertEqual(identity.user_id, original)

    async def test_unlink_preserves_last_login_method_and_requires_password_proof(self):
        owner, session = await self.login()
        self.assertFalse(
            await self.auth.unlink(session.credential, subject=self.subject)
        )
        async with self.sessions.begin() as db:
            user = await db.get(User, owner)
            user.hashed_password = await make_password(PASSWORD)
        self.assertFalse(
            await self.auth.unlink(
                session.credential, subject=self.subject, current_password="wrong"
            )
        )
        self.assertTrue(
            await self.auth.unlink(
                session.credential, subject=self.subject, current_password=PASSWORD
            )
        )

    async def test_failed_exchange_consumes_callback_and_cannot_retry_code(self):
        self.provider.exchange.side_effect = GoogleUnavailable()
        started, state = await self.start()
        for _ in range(2):
            result = await self.auth.callback(
                started.browser_credential, state=state, code="fixture"
            )
            self.assertEqual(result.status, "failed")
        self.provider.exchange.assert_awaited_once()

    async def test_wrong_state_is_bounded_and_does_not_reach_google(self):
        started, state = await self.start()
        for wrong in ["é" * 43, "wrong", "x" * 43, "y" * 43, "z" * 43]:
            result = await self.auth.callback(
                started.browser_credential, state=wrong, code="fixture"
            )
            self.assertEqual(result.status, "failed")
        result = await self.auth.callback(
            started.browser_credential, state=state, code="fixture"
        )
        self.assertEqual(result.status, "failed")
        self.provider.exchange.assert_not_called()

    async def test_link_callback_rejects_different_or_stale_session(self):
        owner, session = await self.owner_session()
        other, another = await self.owner_session()
        started, state = await self.start(
            mode="link", session_credential=session.credential
        )
        result = await self.auth.callback(
            started.browser_credential,
            state=state,
            code="fixture",
            session_credential=another.credential,
        )
        self.assertEqual(result.status, "failed")
        self.assertIsNone(
            await self.auth.start(
                client_ip="192.0.2.1",
                mode="link",
                session_credential=session.credential,
                now=datetime.now(UTC) + timedelta(minutes=6),
            )
        )

    async def test_configuration_change_invalidates_pending_google_flow(self):
        started, state = await self.start()
        changed = GoogleProvider(
            GoogleConfig("changed.apps.googleusercontent.com", "fixture", CALLBACK)
        )
        changed.exchange = AsyncMock()
        changed_auth = GoogleAuth(self.sessions, self.keys, changed)
        result = await changed_auth.callback(
            started.browser_credential, state=state, code="fixture"
        )
        self.assertEqual(result.status, "failed")
        changed.exchange.assert_not_called()
