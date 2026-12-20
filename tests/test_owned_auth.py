import asyncio
import os
from datetime import UTC, datetime, timedelta
from unittest import IsolatedAsyncioTestCase, TestCase, skipUnless
from uuid import uuid4

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.exceptions import AuthenticationError
from app.models.owned_auth import (
    AuthChallenge,
    AuthEmailOutbox,
    AuthIdentity,
    AuthSecurityEvent,
    AuthSession,
    AuthTransaction,
    MfaRecoveryCode,
    UserMfa,
)
from app.models.user import User
from app.services.owned_sessions import (
    ABSOLUTE_LIFETIME,
    IDLE_LIFETIME,
    authenticate_session,
    check_browser_mutation,
    complete_sign_in,
    csrf_proof,
    digest,
    new_credential,
    revoke_all_sessions,
    revoke_session,
)

DB = os.environ.get("FOLIO_TEST_DATABASE_URL")


class SessionBoundaryTests(TestCase):
    def test_credentials_have_separate_namespaces_and_strict_shape(self):
        token = new_credential("fs")
        self.assertEqual(len(digest(token, prefix="fs")), 64)
        self.assertNotEqual(token, new_credential("fs"))
        for invalid in [
            new_credential("ft"),
            token + "x",
            "",
            "Bearer " + token,
            "fs_" + "!" * 43,
        ]:
            with (
                self.subTest(invalid_shape=invalid[:3]),
                self.assertRaises(AuthenticationError),
            ):
                digest(invalid, prefix="fs")

    def test_csrf_requires_exact_origin_and_session_bound_proof(self):
        token, other = new_credential("fs"), new_credential("fs")
        origin = "https://app.saswares.com"
        check_browser_mutation(
            token, origin=origin, trusted_origin=origin, proof=csrf_proof(token)
        )
        for sent_origin, proof in [
            (None, csrf_proof(token)),
            ("null", csrf_proof(token)),
            (origin + ".evil.example", csrf_proof(token)),
            (origin + "/", csrf_proof(token)),
            (origin, None),
            (origin, csrf_proof(other)),
        ]:
            with (
                self.subTest(origin=sent_origin),
                self.assertRaises(AuthenticationError),
            ):
                check_browser_mutation(
                    token, origin=sent_origin, trusted_origin=origin, proof=proof
                )
        with self.assertRaises(ValueError):
            check_browser_mutation(
                token,
                origin=origin,
                trusted_origin=origin + "/path",
                proof=csrf_proof(token),
            )


@skipUnless(DB, "Requires isolated PostgreSQL migrated to f029")
class OwnedSessionTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine(DB)
        self.addAsyncCleanup(self.engine.dispose)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.now = datetime.now(UTC)
        async with self.sessions.begin() as db:
            user = User(
                email=f"{uuid4()}@example.com",
                full_name="Auth fixture",
                email_verified_at=self.now,
            )
            db.add(user)
            await db.flush()
            self.owner = user.id

    async def asyncTearDown(self):
        async with self.sessions.begin() as db:
            await db.execute(delete(User).where(User.id == self.owner))

    async def transaction(self, **changes):
        token = new_credential("ft")
        data = dict(
            user_id=self.owner,
            purpose="sign_in",
            token_digest=digest(token, prefix="ft"),
            security_version=0,
            primary_method="password",
            primary_verified_at=self.now - timedelta(seconds=2),
            mfa_revision=0,
            created_at=self.now - timedelta(seconds=3),
            expires_at=self.now + timedelta(minutes=5),
        )
        data.update(changes)
        async with self.sessions.begin() as db:
            db.add(AuthTransaction(**data))
        return token

    async def issue(self, token=None):
        token = token or await self.transaction()
        async with self.sessions.begin() as db:
            return await complete_sign_in(db, token, now=self.now)

    async def assert_rejected(self, credential, now=None):
        async with self.sessions.begin() as db:
            with self.assertRaises(AuthenticationError):
                await authenticate_session(db, credential, now=now or self.now)

    async def test_complete_proof_issues_only_fingerprinted_revocable_session(self):
        grant = await self.issue()
        self.assertNotIn(grant.credential, repr(grant))
        async with self.sessions.begin() as db:
            stored = await db.get(AuthSession, grant.session_id)
            self.assertEqual(stored.token_digest, digest(grant.credential, prefix="fs"))
            self.assertNotEqual(stored.token_digest, grant.credential)
            self.assertEqual(stored.expires_at, self.now + ABSOLUTE_LIFETIME)
            self.assertEqual(stored.idle_expires_at, self.now + IDLE_LIFETIME)
            self.assertEqual(
                (await authenticate_session(db, grant.credential, now=self.now)).id,
                self.owner,
            )

    async def test_pending_wrong_purpose_stale_locked_proofs_cannot_issue(self):
        for changes in [
            dict(primary_verified_at=None),
            dict(purpose="password_reset"),
            dict(purpose="google"),
            dict(expires_at=self.now),
            dict(primary_verified_at=self.now + timedelta(seconds=1)),
            dict(security_version=1),
            dict(mfa_revision=1),
            dict(failed_attempts=5),
            dict(locked_until=self.now + timedelta(seconds=1)),
        ]:
            with self.subTest(changes=list(changes)):
                token = await self.transaction(**changes)
                with self.assertRaises(AuthenticationError):
                    await self.issue(token)

    async def test_one_login_transaction_cannot_create_two_sessions_concurrently(self):
        token = await self.transaction()
        results = await asyncio.gather(
            self.issue(token), self.issue(token), return_exceptions=True
        )
        self.assertEqual(sum(not isinstance(r, Exception) for r in results), 1)
        self.assertEqual(sum(isinstance(r, AuthenticationError) for r in results), 1)
        async with self.sessions() as db:
            self.assertEqual(
                await db.scalar(
                    select(func.count())
                    .select_from(AuthSession)
                    .where(AuthSession.user_id == self.owner)
                ),
                1,
            )

    async def test_preauth_and_oauth_style_values_are_not_session_credentials(self):
        token = await self.transaction()
        for invalid in [token, "eyJhbGciOiJIUzI1NiJ9.example.signature"]:
            await self.assert_rejected(invalid)

    async def test_revocation_is_scoped_to_the_actual_session_owner(self):
        other_id = uuid4()
        try:
            async with self.sessions.begin() as db:
                db.add(
                    User(
                        id=other_id,
                        email=f"{other_id}@example.com",
                        full_name="Other owner",
                        email_verified_at=self.now,
                    )
                )
            other_token = await self.transaction(user_id=other_id)
            first, other = await self.issue(), await self.issue(other_token)
            async with self.sessions.begin() as db:
                self.assertEqual(
                    (await authenticate_session(db, other.credential, now=self.now)).id,
                    other_id,
                )
                await revoke_all_sessions(db, self.owner)
            await self.assert_rejected(first.credential)
            async with self.sessions.begin() as db:
                self.assertEqual(
                    (await authenticate_session(db, other.credential, now=self.now)).id,
                    other_id,
                )
        finally:
            async with self.sessions.begin() as db:
                await db.execute(delete(User).where(User.id == other_id))

    async def test_individual_and_global_revocation(self):
        first, second = await self.issue(), await self.issue()
        pending = await self.transaction()
        async with self.sessions.begin() as db:
            await revoke_session(db, first.credential)
        await self.assert_rejected(first.credential)
        async with self.sessions.begin() as db:
            self.assertEqual(
                (await authenticate_session(db, second.credential, now=self.now)).id,
                self.owner,
            )
            await revoke_all_sessions(db, self.owner)
        await self.assert_rejected(second.credential)
        with self.assertRaises(AuthenticationError):
            await self.issue(pending)

    async def test_expiry_boundaries_and_activity_do_not_extend_absolute_limit(self):
        grant = await self.issue()
        await self.assert_rejected(grant.credential, self.now + IDLE_LIFETIME)
        async with self.sessions.begin() as db:
            await authenticate_session(
                db, grant.credential, now=self.now + timedelta(minutes=2)
            )
            session = await db.get(
                AuthSession, grant.session_id, populate_existing=True
            )
            self.assertEqual(
                session.idle_expires_at, self.now + timedelta(minutes=2) + IDLE_LIFETIME
            )
            session.last_seen_at = session.expires_at - timedelta(minutes=2)
            session.idle_expires_at = session.expires_at
        async with self.sessions.begin() as db:
            await authenticate_session(
                db, grant.credential, now=grant.expires_at - timedelta(minutes=1)
            )
            self.assertEqual(
                (
                    await db.get(AuthSession, grant.session_id, populate_existing=True)
                ).idle_expires_at,
                grant.expires_at,
            )
        await self.assert_rejected(grant.credential, grant.expires_at)

    async def test_account_disabled_deleted_unverified_or_version_changed_rejects(self):
        grant = await self.issue()
        for changes in [
            dict(is_active=False),
            dict(deletion_requested_at=self.now),
            dict(email_verified_at=None),
            dict(security_version=1),
        ]:
            async with self.sessions.begin() as db:
                user = await db.get(User, self.owner)
                originals = {key: getattr(user, key) for key in changes}
                for key, value in changes.items():
                    setattr(user, key, value)
            await self.assert_rejected(grant.credential)
            token = await self.transaction()
            with self.assertRaises(AuthenticationError):
                await self.issue(token)
            async with self.sessions.begin() as db:
                user = await db.get(User, self.owner)
                for key, value in originals.items():
                    setattr(user, key, value)

    async def test_google_and_password_both_require_current_mfa_proof(self):
        async with self.sessions.begin() as db:
            db.add(
                UserMfa(
                    user_id=self.owner,
                    totp_enabled=True,
                    totp_ciphertext=b"fixture-ciphertext-not-a-real-seed",
                    totp_key_id="fixture",
                    revision=1,
                )
            )
        for primary in ["google", "password"]:
            with self.assertRaises(AuthenticationError):
                await self.issue(
                    await self.transaction(primary_method=primary, mfa_revision=1)
                )
            grant = await self.issue(
                await self.transaction(
                    primary_method=primary,
                    mfa_method="totp",
                    mfa_verified_at=self.now - timedelta(seconds=1),
                    mfa_revision=1,
                )
            )
            async with self.sessions.begin() as db:
                await authenticate_session(db, grant.credential, now=self.now)
        with self.assertRaises(AuthenticationError):
            await self.issue(
                await self.transaction(
                    mfa_method="email", mfa_verified_at=self.now, mfa_revision=1
                )
            )

    async def test_mfa_enrollment_invalidates_preexisting_session(self):
        grant = await self.issue()
        async with self.sessions.begin() as db:
            db.add(UserMfa(user_id=self.owner, email_enabled=True, revision=1))
        await self.assert_rejected(grant.credential)

    async def test_two_email_codes_do_not_count_as_independent_factors(self):
        async with self.sessions.begin() as db:
            db.add(UserMfa(user_id=self.owner, email_enabled=True, revision=1))
        with self.assertRaises(AuthenticationError):
            await self.issue(
                await self.transaction(
                    primary_method="email_code",
                    mfa_method="email",
                    mfa_verified_at=self.now,
                    mfa_revision=1,
                )
            )
        await self.issue(
            await self.transaction(
                primary_method="password",
                mfa_method="email",
                mfa_verified_at=self.now,
                mfa_revision=1,
            )
        )

    async def test_schema_rejects_unconfirmed_active_factor_and_duplicate_identity(
        self,
    ):
        for data in [
            dict(totp_enabled=True),
            dict(revision=-1),
            dict(pending_ciphertext=b"pending"),
        ]:
            with self.assertRaises(IntegrityError):
                async with self.sessions.begin() as db:
                    db.add(UserMfa(user_id=self.owner, **data))
        async with self.sessions.begin() as db:
            db.add(
                AuthIdentity(
                    user_id=self.owner,
                    provider="google",
                    issuer="https://accounts.google.com",
                    subject=str(uuid4()),
                )
            )
        async with self.sessions() as db:
            identity = await db.scalar(
                select(AuthIdentity).where(AuthIdentity.user_id == self.owner)
            )
            subject = identity.subject
        with self.assertRaises(IntegrityError):
            async with self.sessions.begin() as db:
                db.add(
                    AuthIdentity(
                        user_id=self.owner,
                        provider="google",
                        issuer="https://accounts.google.com",
                        subject=subject,
                    )
                )

    async def test_deletion_cascades_secrets_and_delivery_but_retains_anonymous_audit(
        self,
    ):
        grant = await self.issue()
        async with self.sessions.begin() as db:
            tx = await db.scalar(
                select(AuthTransaction).where(AuthTransaction.user_id == self.owner)
            )
            challenge = AuthChallenge(
                transaction_id=tx.id,
                purpose="email_login",
                code_digest="1" * 64,
                hash_key_id="fixture",
                created_at=self.now,
                expires_at=self.now + timedelta(minutes=5),
                next_send_at=self.now,
            )
            db.add(challenge)
            await db.flush()
            db.add_all(
                [
                    UserMfa(user_id=self.owner),
                    AuthIdentity(
                        user_id=self.owner,
                        provider="google",
                        issuer="https://accounts.google.com",
                        subject=str(uuid4()),
                    ),
                    MfaRecoveryCode(
                        user_id=self.owner,
                        set_id=uuid4(),
                        code_digest=str(uuid4()).replace("-", "") * 2,
                        hash_key_id="fixture",
                        created_at=self.now,
                    ),
                    AuthSecurityEvent(
                        user_id=self.owner, event_type="login_succeeded", succeeded=True
                    ),
                ]
            )
            outbox = AuthEmailOutbox(
                user_id=self.owner,
                transaction_id=tx.id,
                challenge_id=challenge.id,
                dedupe_id=uuid4(),
                template="email_login",
                payload_ciphertext=b"fixture-ciphertext",
                payload_key_id="fixture",
                created_at=self.now,
                expires_at=self.now + timedelta(minutes=5),
                next_attempt_at=self.now,
            )
            db.add(outbox)
            await db.flush()
            tx_id, challenge_id, outbox_id = tx.id, challenge.id, outbox.id
            event_id = await db.scalar(
                select(AuthSecurityEvent.id).where(
                    AuthSecurityEvent.user_id == self.owner
                )
            )
            await db.execute(delete(User).where(User.id == self.owner))
        async with self.sessions() as db:
            for model, key in [
                (AuthSession, grant.session_id),
                (AuthTransaction, tx_id),
                (AuthChallenge, challenge_id),
                (AuthEmailOutbox, outbox_id),
                (UserMfa, self.owner),
            ]:
                self.assertIsNone(await db.get(model, key))
            for model in [AuthIdentity, MfaRecoveryCode]:
                self.assertEqual(
                    await db.scalar(
                        select(func.count())
                        .select_from(model)
                        .where(model.user_id == self.owner)
                    ),
                    0,
                )
            self.assertIsNone((await db.get(AuthSecurityEvent, event_id)).user_id)
