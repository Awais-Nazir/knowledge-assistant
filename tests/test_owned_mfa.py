import asyncio
import math
import os
import secrets
from datetime import UTC, datetime, timedelta
from unittest import IsolatedAsyncioTestCase, TestCase, skipUnless
from uuid import uuid4

import pyotp
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.exceptions import AuthenticationError
from app.models.owned_auth import (
    AuthEmailOutbox,
    AuthTransaction,
    MfaRecoveryCode,
    UserMfa,
)
from app.models.user import User
from app.services.owned_auth_crypto import AuthKeys
from app.services.owned_email_auth import EmailAuth
from app.services.owned_mfa import RECOVERY_ALPHABET, MfaService, digits, recovery_input
from app.services.owned_passwords import make_password
from app.services.owned_sessions import authenticate_session, complete_sign_in

DB = os.environ.get("FOLIO_TEST_DATABASE_URL")


class MfaInputTests(TestCase):
    def test_paste_normalization_and_recovery_entropy(self):
        self.assertEqual(digits("482 913"), "482913")
        self.assertEqual(digits("482-913"), "482913")
        for invalid in ["12345", "١٢٣٤٥٦", "abc123456", "1" * 100, None]:
            with self.subTest(shape=type(invalid).__name__):
                self.assertIsNone(digits(invalid))
        self.assertGreater(28 * math.log2(len(RECOVERY_ALPHABET)), 128)
        self.assertEqual(
            recovery_input("abcd-efgh-jkmn-pqrs-tuvw-xyz2-3456"),
            "ABCDEFGHJKMNPQRSTUVWXYZ23456",
        )
        self.assertIsNone(recovery_input("O" * 28))


@skipUnless(DB, "Requires isolated PostgreSQL at f030")
class MfaLifecycleTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine(DB)
        self.addAsyncCleanup(self.engine.dispose)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.keys = AuthKeys(
            "test", {"test": secrets.token_bytes(32)}, secrets.token_bytes(32)
        )
        self.mfa, self.email = MfaService(self.keys), EmailAuth(self.keys)
        self.now = datetime.fromtimestamp(
            int(datetime.now(UTC).timestamp()) // 30 * 30, UTC
        )
        async with self.sessions.begin() as db:
            user = User(
                email=f"{uuid4()}@example.com",
                full_name="MFA fixture",
                email_verified_at=self.now,
                security_version=0,
            )
            db.add(user)
            await db.flush()
            self.owner = user.id
            primary = await self.email._primary_grant(db, user, "google", self.now)
            self.session = await complete_sign_in(db, primary.credential, now=self.now)

    async def asyncTearDown(self):
        async with self.sessions.begin() as db:
            await db.execute(delete(User).where(User.id == self.owner))

    async def enable_totp(self):
        async with self.sessions.begin() as db:
            enrollment = await self.mfa.begin_totp(
                db, self.session.credential, now=self.now
            )
        self.assertIsNotNone(enrollment)
        async with self.sessions.begin() as db:
            result = await self.mfa.confirm(
                db,
                self.session.credential,
                enrollment.transaction.credential,
                pyotp.TOTP(enrollment.secret).at(self.now),
                method="totp",
                now=self.now,
            )
        self.assertIsNotNone(result)
        self.session = result.session
        return enrollment.secret, result.recovery_codes

    async def login_tx(self, primary="google", now=None):
        async with self.sessions.begin() as db:
            user = await db.get(User, self.owner)
            return await self.email._primary_grant(db, user, primary, now or self.now)

    async def verify(self, token, code, method="totp", now=None):
        async with self.sessions.begin() as db:
            return await self.mfa.verify(
                db, token.credential, code, method=method, now=now or self.now
            )

    async def code(self, purpose):
        async with self.sessions() as db:
            mail = await db.scalar(
                select(AuthEmailOutbox)
                .where(
                    AuthEmailOutbox.user_id == self.owner,
                    AuthEmailOutbox.template == purpose,
                    AuthEmailOutbox.status == "pending",
                )
                .order_by(AuthEmailOutbox.created_at.desc())
            )
            return self.keys.open(
                mail.payload_ciphertext,
                mail.payload_key_id,
                purpose="mail",
                row_id=mail.id,
            )["code"]

    async def test_pending_setup_and_confirmation_single_use(
        self,
    ):
        async with self.sessions.begin() as db:
            enrollment = await self.mfa.begin_totp(
                db, self.session.credential, now=self.now
            )
            status = await self.mfa.status(db, self.session.credential, now=self.now)
            self.assertFalse(status["totp_enabled"])
            self.assertNotIn(enrollment.secret, repr(enrollment))
            self.assertTrue(enrollment.qr.startswith("data:image/svg+xml;base64,"))
            with self.assertRaises(AuthenticationError):
                await authenticate_session(
                    db, enrollment.transaction.credential, now=self.now
                )
        old_session = self.session
        async with self.sessions.begin() as db:
            result = await self.mfa.confirm(
                db,
                self.session.credential,
                enrollment.transaction.credential,
                pyotp.TOTP(enrollment.secret).at(self.now),
                method="totp",
                now=self.now,
            )
            self.assertEqual(len(result.recovery_codes), 10)
        async with self.sessions.begin() as db:
            self.assertIsNone(
                await self.mfa.confirm(
                    db,
                    old_session.credential,
                    enrollment.transaction.credential,
                    pyotp.TOTP(enrollment.secret).at(self.now),
                    method="totp",
                    now=self.now,
                )
            )
            with self.assertRaises(AuthenticationError):
                await authenticate_session(db, old_session.credential, now=self.now)

    async def test_totp_ciphertext_and_backup_digests_never_store_plain_secrets(self):
        secret, codes = await self.enable_totp()
        async with self.sessions() as db:
            factor = await db.get(UserMfa, self.owner)
            self.assertNotIn(secret.encode(), factor.totp_ciphertext)
            self.assertIsNone(factor.pending_ciphertext)
            rows = (
                await db.scalars(
                    select(MfaRecoveryCode).where(MfaRecoveryCode.user_id == self.owner)
                )
            ).all()
            self.assertEqual(len(rows), 10)
            self.assertEqual(len(set(row.set_id for row in rows)), 1)
            for code in codes:
                self.assertEqual(len(recovery_input(code)), 28)
                self.assertNotIn(code, [row.code_digest for row in rows])

    async def test_totp_setup_code_replay_and_cross_login_replay_are_rejected(self):
        secret, _ = await self.enable_totp()
        first = await self.login_tx()
        self.assertIsNone(await self.verify(first, pyotp.TOTP(secret).at(self.now)))
        later = self.now + timedelta(seconds=30)
        one, two = await self.login_tx(now=later), await self.login_tx(now=later)
        code = pyotp.TOTP(secret).at(later)
        results = await asyncio.gather(
            self.verify(one, code, now=later), self.verify(two, code, now=later)
        )
        self.assertEqual(sum(result is not None for result in results), 1)

    async def test_account_lock_survives_new_login_transactions_and_expires(self):
        secret, _ = await self.enable_totp()
        later = self.now + timedelta(seconds=30)
        tx = await self.login_tx(now=later)
        for _ in range(5):
            self.assertIsNone(await self.verify(tx, "wrong", now=later))
        another = await self.login_tx(now=later)
        self.assertIsNone(
            await self.verify(another, pyotp.TOTP(secret).at(later), now=later)
        )
        async with self.sessions() as db:
            factor = await db.get(UserMfa, self.owner)
            self.assertEqual(factor.failed_attempts, 5)
            self.assertEqual(factor.locked_until, later + timedelta(minutes=15))
        after = later + timedelta(minutes=15, seconds=1)
        fresh = await self.login_tx(now=after)
        self.assertIsNotNone(
            await self.verify(fresh, pyotp.TOTP(secret).at(after), now=after)
        )

    async def test_google_and_password_require_mfa_and_totp_is_preferred_without_email(
        self,
    ):
        await self.enable_totp()
        for primary in ["google", "password", "email_code"]:
            tx = await self.login_tx(primary)
            async with self.sessions.begin() as db:
                choice = await self.mfa.challenge(db, tx.credential, now=self.now)
                self.assertEqual(choice["preferred"], "totp")
                with self.assertRaises(AuthenticationError):
                    await complete_sign_in(db, tx.credential, now=self.now)
        async with self.sessions() as db:
            self.assertEqual(
                await db.scalar(
                    select(func.count())
                    .select_from(AuthEmailOutbox)
                    .where(
                        AuthEmailOutbox.user_id == self.owner,
                        AuthEmailOutbox.template == "mfa_email",
                    )
                ),
                0,
            )

    async def test_recovery_is_single_use_revokes_sessions_and_preserves_methods(self):
        _, codes = await self.enable_totp()
        token = await self.login_tx()
        result = await self.verify(
            token, codes[0].lower().replace("-", " "), "recovery"
        )
        self.assertIsNotNone(result)
        async with self.sessions.begin() as db:
            with self.assertRaises(AuthenticationError):
                await authenticate_session(db, self.session.credential, now=self.now)
            self.assertTrue((await db.get(UserMfa, self.owner)).totp_enabled)
            self.assertEqual(
                (await self.mfa.status(db, result.credential, now=self.now))[
                    "recovery_remaining"
                ],
                9,
            )
        another = await self.login_tx()
        self.assertIsNone(await self.verify(another, codes[0], "recovery"))

    async def test_concurrent_recovery_code_has_one_winner(self):
        _, codes = await self.enable_totp()
        first, second = await self.login_tx(), await self.login_tx()
        results = await asyncio.gather(
            self.verify(first, codes[0], "recovery"),
            self.verify(second, codes[0], "recovery"),
        )
        self.assertEqual(sum(result is not None for result in results), 1)

    async def test_email_setup_requires_proof_then_only_email_login_can_use_recovery(
        self,
    ):
        async with self.sessions.begin() as db:
            setup = await self.mfa.begin_email(
                db, self.session.credential, now=self.now
            )
            self.assertIsNotNone(setup)
            self.assertFalse(
                (await self.mfa.status(db, self.session.credential, now=self.now))[
                    "email_enabled"
                ]
            )
        code = await self.code("mfa_email_enroll")
        async with self.sessions.begin() as db:
            result = await self.mfa.confirm(
                db,
                self.session.credential,
                setup.transaction.credential,
                code,
                method="email",
                now=self.now,
            )
        self.assertEqual(len(result.recovery_codes), 10)
        tx = await self.login_tx("email_code")
        async with self.sessions.begin() as db:
            choices = await self.mfa.challenge(db, tx.credential, now=self.now)
            self.assertEqual(choices["methods"], ["recovery"])
            self.assertIsNone(
                await self.mfa.send_email(db, tx.credential, now=self.now)
            )
        self.assertIsNone(await self.verify(tx, code, "email"))

    async def test_email_as_first_factor_cannot_enable_email_as_only_mfa(self):
        async with self.sessions.begin() as db:
            user = await db.get(User, self.owner)
            token = await self.email._primary_grant(db, user, "email_code", self.now)
            session = await complete_sign_in(db, token.credential, now=self.now)
        async with self.sessions.begin() as db:
            self.assertIsNone(
                await self.mfa.begin_email(db, session.credential, now=self.now)
            )

    async def test_second_method_preserves_original_recovery_set(self):
        _, codes = await self.enable_totp()
        async with self.sessions.begin() as db:
            setup = await self.mfa.begin_email(
                db, self.session.credential, now=self.now
            )
        code = await self.code("mfa_email_enroll")
        async with self.sessions.begin() as db:
            result = await self.mfa.confirm(
                db,
                self.session.credential,
                setup.transaction.credential,
                code,
                method="email",
                now=self.now,
            )
            self.assertIsNone(result.recovery_codes)
            self.assertEqual(
                (await self.mfa.status(db, result.session.credential, now=self.now))[
                    "recovery_remaining"
                ],
                10,
            )
        token = await self.login_tx()
        self.assertIsNotNone(await self.verify(token, codes[0], "recovery"))

    async def test_email_codes_single_use_expire_and_resend_keeps_attempts(self):
        async with self.sessions.begin() as db:
            setup = await self.mfa.begin_email(
                db, self.session.credential, now=self.now
            )
        code = await self.code("mfa_email_enroll")
        async with self.sessions.begin() as db:
            await self.mfa.confirm(
                db,
                self.session.credential,
                setup.transaction.credential,
                code,
                method="email",
                now=self.now,
            )
        tx = await self.login_tx()
        async with self.sessions.begin() as db:
            self.assertIsNotNone(
                await self.mfa.send_email(db, tx.credential, now=self.now)
            )
            self.assertIsNone(
                await self.mfa.send_email(db, tx.credential, now=self.now)
            )
        self.assertIsNone(await self.verify(tx, "wrong", "email"))
        # One more admitted mail fits the shared three/hour address cap.
        async with self.sessions.begin() as db:
            self.assertIsNotNone(
                await self.mfa.send_email(
                    db, tx.credential, now=self.now + timedelta(seconds=61)
                )
            )
        newest = await self.code("mfa_email")
        later = self.now + timedelta(seconds=62)
        result = await self.verify(tx, newest, "email", now=later)
        self.assertIsNotNone(result)
        self.assertIsNone(await self.verify(tx, newest, "email", now=later))
        async with self.sessions() as db:
            record = await db.scalar(
                select(AuthTransaction).where(
                    AuthTransaction.user_id == self.owner,
                    AuthTransaction.purpose == "sign_in",
                    AuthTransaction.consumed_at == later,
                )
            )
            self.assertEqual(record.failed_attempts, 1)

    async def test_sensitive_changes_require_fresh_full_assurance_and_current_password(
        self,
    ):
        _, codes = await self.enable_totp()
        async with self.sessions.begin() as db:
            user = await db.get(User, self.owner)
            user.hashed_password = await make_password("a correct horse battery staple")
        async with self.sessions.begin() as db:
            self.assertFalse(
                await self.mfa.disable(
                    db,
                    self.session.credential,
                    method="totp",
                    password="wrong",
                    now=self.now,
                )
            )
            self.assertIsNone(
                await self.mfa.regenerate(
                    db,
                    self.session.credential,
                    password="a correct horse battery staple",
                    now=self.now + timedelta(minutes=6),
                )
            )
        async with self.sessions.begin() as db:
            self.assertTrue(
                await self.mfa.disable(
                    db,
                    self.session.credential,
                    method="totp",
                    password="a correct horse battery staple",
                    now=self.now,
                )
            )
        async with self.sessions.begin() as db:
            self.assertEqual(
                await db.scalar(
                    select(func.count())
                    .select_from(MfaRecoveryCode)
                    .where(MfaRecoveryCode.user_id == self.owner)
                ),
                0,
            )
            with self.assertRaises(AuthenticationError):
                await authenticate_session(db, self.session.credential, now=self.now)

    async def test_regeneration_invalidates_old_codes_and_sessions(self):
        _, codes = await self.enable_totp()
        async with self.sessions.begin() as db:
            fresh = await self.mfa.regenerate(db, self.session.credential, now=self.now)
            self.assertEqual(len(fresh), 10)
        old = await self.login_tx()
        self.assertIsNone(await self.verify(old, codes[0], "recovery"))
        tx = await self.login_tx()
        self.assertIsNotNone(await self.verify(tx, fresh[0], "recovery"))

    async def test_wrong_purpose_owner_expiry_and_replaced_pending_setup_fail(self):
        async with self.sessions.begin() as db:
            first = await self.mfa.begin_totp(db, self.session.credential, now=self.now)
        async with self.sessions.begin() as db:
            second = await self.mfa.begin_totp(
                db, self.session.credential, now=self.now
            )
        async with self.sessions.begin() as db:
            self.assertIsNone(
                await self.mfa.confirm(
                    db,
                    self.session.credential,
                    first.transaction.credential,
                    pyotp.TOTP(first.secret).at(self.now),
                    method="totp",
                    now=self.now,
                )
            )
            self.assertIsNone(
                await self.mfa.confirm(
                    db,
                    self.session.credential,
                    second.transaction.credential,
                    pyotp.TOTP(second.secret).at(self.now),
                    method="email",
                    now=self.now,
                )
            )
            self.assertIsNone(
                await self.mfa.confirm(
                    db,
                    self.session.credential,
                    second.transaction.credential,
                    pyotp.TOTP(second.secret).at(self.now),
                    method="totp",
                    now=self.now + timedelta(minutes=5),
                )
            )

    async def test_database_enforces_nonnegative_mfa_attempt_counter(self):
        async with self.sessions.begin() as db:
            db.add(UserMfa(user_id=self.owner, failed_attempts=-1))
            with self.assertRaises(IntegrityError):
                await db.flush()
            await db.rollback()

    async def test_email_enrollment_resend_keeps_attempts_and_expires_pending(self):
        async with self.sessions.begin() as db:
            setup = await self.mfa.begin_email(
                db, self.session.credential, now=self.now
            )
        async with self.sessions.begin() as db:
            self.assertIsNone(
                await self.mfa.confirm(
                    db,
                    self.session.credential,
                    setup.transaction.credential,
                    "wrong",
                    method="email",
                    now=self.now,
                )
            )
            self.assertIsNone(
                await self.mfa.resend_setup(
                    db,
                    self.session.credential,
                    setup.transaction.credential,
                    now=self.now,
                )
            )
        later = self.now + timedelta(seconds=61)
        async with self.sessions.begin() as db:
            self.assertIsNotNone(
                await self.mfa.resend_setup(
                    db, self.session.credential, setup.transaction.credential, now=later
                )
            )
        code = await self.code("mfa_email_enroll")
        async with self.sessions.begin() as db:
            result = await self.mfa.confirm(
                db,
                self.session.credential,
                setup.transaction.credential,
                code,
                method="email",
                now=later,
            )
            self.assertIsNotNone(result)
            self.assertEqual((await db.get(UserMfa, self.owner)).failed_attempts, 0)

    async def test_expired_pending_seed_is_scrubbed_without_activating_factor(self):
        async with self.sessions.begin() as db:
            await self.mfa.begin_totp(db, self.session.credential, now=self.now)
        async with self.sessions.begin() as db:
            self.assertEqual(
                await self.mfa.expire_pending(db, now=self.now + timedelta(minutes=6)),
                1,
            )
            row = await db.get(UserMfa, self.owner)
            self.assertFalse(row.totp_enabled)
            self.assertIsNone(row.pending_ciphertext)

    async def test_key_rotation_preserves_existing_totp_and_recovery_proofs(self):
        secret, codes = await self.enable_totp()
        self.mfa = MfaService(
            AuthKeys(
                "next",
                {"test": self.keys.keys["test"], "next": secrets.token_bytes(32)},
                self.keys.rate_key,
            )
        )
        later = self.now + timedelta(seconds=30)
        token = await self.login_tx(now=later)
        self.assertIsNotNone(
            await self.verify(token, pyotp.TOTP(secret).at(later), now=later)
        )
        token = await self.login_tx(now=later)
        self.assertIsNotNone(await self.verify(token, codes[0], "recovery", now=later))

    async def test_cross_owner_confirmation_is_rejected_before_owner_locking(self):
        async with self.sessions.begin() as db:
            setup = await self.mfa.begin_totp(db, self.session.credential, now=self.now)
            other = User(
                email=f"{uuid4()}@example.com",
                full_name="Other",
                email_verified_at=self.now,
                security_version=0,
            )
            db.add(other)
            await db.flush()
            other_id = other.id
            primary = await self.email._primary_grant(db, other, "google", self.now)
            session = await complete_sign_in(db, primary.credential, now=self.now)
        try:
            async with self.sessions.begin() as db:
                self.assertIsNone(
                    await self.mfa.confirm(
                        db,
                        session.credential,
                        setup.transaction.credential,
                        pyotp.TOTP(setup.secret).at(self.now),
                        method="totp",
                        now=self.now,
                    )
                )
        finally:
            async with self.sessions.begin() as db:
                await db.execute(delete(User).where(User.id == other_id))
