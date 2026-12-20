import asyncio
import os
import secrets
from datetime import UTC, datetime, timedelta
from unittest import IsolatedAsyncioTestCase, TestCase, skipUnless
from unittest.mock import Mock
from uuid import uuid4

import bcrypt
from cryptography.exceptions import InvalidTag
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.exceptions import AuthenticationError
from app.models.billing import SubscriptionPeriod
from app.models.owned_auth import (
    AuthEmailOutbox,
    AuthSecurityEvent,
    AuthTransaction,
    UserMfa,
)
from app.models.user import User
from app.services.email import EmailDeliveryError
from app.services.owned_auth_crypto import AuthKeys
from app.services.owned_auth_mail import dispatch_one, expire_payloads
from app.services.owned_email_auth import EmailAuth
from app.services.owned_passwords import check_password, make_password
from app.services.owned_sessions import authenticate_session, complete_sign_in, digest

DB = os.environ.get("FOLIO_TEST_DATABASE_URL")
PASSWORD = "a correct horse battery staple"


class CryptoTests(TestCase):
    def test_ciphertext_is_bound_to_row_purpose_and_rotatable_key(self):
        old = secrets.token_bytes(32)
        keys = AuthKeys("old", {"old": old}, secrets.token_bytes(32))
        row = uuid4()
        cipher, key_id = keys.seal(
            {"secret": "not-in-plaintext"}, purpose="mail", row_id=row
        )
        self.assertNotIn(b"not-in-plaintext", cipher)
        rotated = AuthKeys(
            "new", {"old": old, "new": secrets.token_bytes(32)}, keys.rate_key
        )
        self.assertEqual(
            rotated.open(cipher, key_id, purpose="mail", row_id=row),
            {"secret": "not-in-plaintext"},
        )
        for purpose, target in [("transaction", row), ("mail", uuid4())]:
            with self.subTest(purpose=purpose), self.assertRaises(InvalidTag):
                rotated.open(cipher, key_id, purpose=purpose, row_id=target)
        self.assertNotEqual(
            keys.code_digest(
                "123456", purpose="email_verify", row_id=row, key_id="old"
            ),
            keys.code_digest(
                "123456", purpose="password_reset", row_id=row, key_id="old"
            ),
        )
        self.assertNotIn(old.hex(), repr(keys))


class PasswordTests(IsolatedAsyncioTestCase):
    async def test_argon_policy_and_malformed_inputs(self):
        hashed = await make_password(PASSWORD)
        self.assertTrue(hashed.startswith("$argon2id$"))
        self.assertTrue((await check_password(PASSWORD, hashed))[0])
        for candidate in ["wrong", "x" * 129, None]:
            with self.subTest(candidate_type=type(candidate).__name__):
                self.assertFalse((await check_password(candidate, hashed))[0])
        self.assertFalse((await check_password(PASSWORD, "damaged-hash"))[0])
        self.assertFalse((await check_password(PASSWORD, None))[0])
        for candidate in ["short", "passwordpassword", "x" * 129]:
            with self.subTest(policy=True), self.assertRaises(ValueError):
                await make_password(candidate)

    async def test_legacy_bcrypt_proof_upgrades_without_changing_unicode_password(self):
        original = "Cafe\u0301 with a long password"
        legacy = bcrypt.hashpw(original.encode(), bcrypt.gensalt(rounds=4)).decode()
        valid, upgraded = await check_password(original, legacy)
        self.assertTrue(valid)
        self.assertTrue(upgraded.startswith("$argon2id$"))
        self.assertTrue((await check_password(original, upgraded))[0])
        self.assertFalse((await check_password("wrong", legacy))[0])


@skipUnless(DB, "Requires isolated PostgreSQL at f029")
class EmailLifecycleTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine(DB)
        self.addAsyncCleanup(self.engine.dispose)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.keys = AuthKeys(
            "test", {"test": secrets.token_bytes(32)}, secrets.token_bytes(32)
        )
        self.auth = EmailAuth(self.keys)
        self.now = datetime.now(UTC)
        self.email = f"{uuid4()}@example.com"
        self.tx_ids = []
        self.user_ids = []
        self.event_ids = []

    async def asyncTearDown(self):
        async with self.sessions.begin() as db:
            await db.execute(
                delete(AuthTransaction).where(AuthTransaction.id.in_(self.tx_ids))
            )
            await db.execute(delete(User).where(User.email == self.email))
            # Only this test's HMAC correlation namespace is removed.
            await db.execute(
                delete(AuthSecurityEvent).where(
                    AuthSecurityEvent.id.in_(self.event_ids)
                )
            )

    async def start(self, purpose="signup", **kwargs):
        async with self.sessions.begin() as db:
            grant = await self.auth.start_email(
                db,
                self.email,
                purpose=purpose,
                full_name="Test owner",
                client_ip="192.0.2.1",
                now=self.now,
                **kwargs,
            )
            tx = await db.scalar(
                select(AuthTransaction).where(
                    AuthTransaction.token_digest
                    == digest(grant.credential, prefix="ft")
                )
            )
            if tx:
                self.tx_ids.append(tx.id)
            events = (
                await db.scalars(
                    select(AuthSecurityEvent).where(
                        AuthSecurityEvent.created_at == self.now
                    )
                )
            ).all()
            self.event_ids.extend(e.id for e in events)
        return grant

    async def payload(self, grant):
        async with self.sessions() as db:
            tx = await db.scalar(
                select(AuthTransaction).where(
                    AuthTransaction.token_digest
                    == digest(grant.credential, prefix="ft")
                )
            )
            mail = await db.scalar(
                select(AuthEmailOutbox).where(
                    AuthEmailOutbox.transaction_id == tx.id,
                    AuthEmailOutbox.status == "pending",
                )
            )
            return self.keys.open(
                mail.payload_ciphertext,
                mail.payload_key_id,
                purpose="mail",
                row_id=mail.id,
            )

    async def verify(self, grant, code, purpose="signup", now=None):
        async with self.sessions.begin() as db:
            return await self.auth.verify_code(
                db, grant.credential, code, purpose=purpose, now=now or self.now
            )

    async def signup(self, *, password=PASSWORD, defer=False):
        grant = await self.start()
        self.assertTrue(await self.verify(grant, (await self.payload(grant))["code"]))
        async with self.sessions.begin() as db:
            primary = await self.auth.finish_signup(
                db,
                grant.credential,
                password=password,
                defer_password=defer,
                now=self.now,
            )
            user = await db.scalar(select(User).where(User.email == self.email))
            self.owner = user.id
        return grant, primary

    async def test_no_user_or_trial_before_verification_and_single_activation(self):
        grant = await self.start()
        async with self.sessions.begin() as db:
            self.assertIsNone(
                await db.scalar(select(User).where(User.email == self.email))
            )
            self.assertIsNone(
                await self.auth.finish_signup(
                    db, grant.credential, password=PASSWORD, now=self.now
                )
            )
        payload = await self.payload(grant)
        self.assertTrue(await self.verify(grant, payload["code"]))
        self.assertFalse(await self.verify(grant, payload["code"]))

        async def finish():
            async with self.sessions.begin() as db:
                return await self.auth.finish_signup(
                    db, grant.credential, password=PASSWORD, now=self.now
                )

        results = await asyncio.gather(finish(), finish())
        self.assertEqual(sum(r is not None for r in results), 1)
        async with self.sessions.begin() as db:
            user = await db.scalar(select(User).where(User.email == self.email))
            self.assertEqual(user.email_verified_at, self.now)
            self.assertEqual(
                await db.scalar(
                    select(func.count())
                    .select_from(SubscriptionPeriod)
                    .where(SubscriptionPeriod.user_id == user.id)
                ),
                1,
            )
            primary = next(r for r in results if r)
            session = await complete_sign_in(db, primary.credential, now=self.now)
            self.assertEqual(
                (await authenticate_session(db, session.credential, now=self.now)).id,
                user.id,
            )

    async def test_expiry_purpose_binding_and_attempts_survive_resend(self):
        grant = await self.start()
        old = (await self.payload(grant))["code"]
        self.assertFalse(await self.verify(grant, old, purpose="password_reset"))
        wrong = "000000" if old != "000000" else "111111"
        for _ in range(4):
            self.assertFalse(await self.verify(grant, wrong))
        async with self.sessions.begin() as db:
            self.assertFalse(
                await self.auth.resend(
                    db,
                    grant.credential,
                    purpose="signup",
                    client_ip="192.0.2.1",
                    now=self.now,
                )
            )
            self.assertTrue(
                await self.auth.resend(
                    db,
                    grant.credential,
                    purpose="signup",
                    client_ip="192.0.2.1",
                    now=self.now + timedelta(seconds=61),
                )
            )
        current = (await self.payload(grant))["code"]
        self.assertFalse(
            await self.verify(grant, "xxxxxx", now=self.now + timedelta(seconds=62))
        )
        self.assertFalse(
            await self.verify(grant, current, now=self.now + timedelta(seconds=63))
        )
        async with self.sessions() as db:
            tx = await db.get(AuthTransaction, self.tx_ids[0])
            self.assertEqual(tx.failed_attempts, 5)
        another = await self.start()
        code = (await self.payload(another))["code"]
        self.assertFalse(
            await self.verify(another, code, now=self.now + timedelta(minutes=10))
        )

    async def test_deferred_password_login_and_signup_collision(
        self,
    ):
        _, primary = await self.signup(password=None, defer=True)
        async with self.sessions.begin() as db:
            self.assertIsNone((await db.get(User, self.owner)).hashed_password)
            await complete_sign_in(db, primary.credential, now=self.now)
        login = await self.start("email_login")
        self.assertTrue(
            await self.verify(login, (await self.payload(login))["code"], "email_login")
        )
        async with self.sessions.begin() as db:
            await complete_sign_in(db, login.credential, now=self.now)
        await self.start()
        async with self.sessions() as db:
            self.assertEqual(
                await db.scalar(
                    select(func.count())
                    .select_from(AuthEmailOutbox)
                    .where(AuthEmailOutbox.transaction_id == self.tx_ids[-1])
                ),
                0,
            )

    async def test_password_login_is_restricted_and_mfa_cannot_be_bypassed(self):
        await self.signup()
        async with self.sessions.begin() as db:
            self.assertIsNone(
                await self.auth.password_login(
                    db, self.email, "wrong", client_ip="192.0.2.1", now=self.now
                )
            )
            db.add(UserMfa(user_id=self.owner, email_enabled=True, revision=1))
        async with self.sessions.begin() as db:
            primary = await self.auth.password_login(
                db, self.email, PASSWORD, client_ip="192.0.2.1", now=self.now
            )
            self.assertIsNotNone(primary)
            with self.assertRaises(AuthenticationError):
                await complete_sign_in(db, primary.credential, now=self.now)
        email = await self.start("email_login")
        self.assertTrue(
            await self.verify(email, (await self.payload(email))["code"], "email_login")
        )
        async with self.sessions.begin() as db:
            tx = await db.get(AuthTransaction, self.tx_ids[-1])
            tx.mfa_method, tx.mfa_verified_at = "email", self.now
            await db.flush()
            with self.assertRaises(AuthenticationError):
                await complete_sign_in(db, email.credential, now=self.now)

    async def test_reset_single_use_revokes_sessions_and_preserves_mfa(
        self,
    ):
        _, primary = await self.signup()
        async with self.sessions.begin() as db:
            session = await complete_sign_in(db, primary.credential, now=self.now)
        reset = await self.start("password_reset")
        self.assertTrue(
            await self.verify(
                reset, (await self.payload(reset))["code"], "password_reset"
            )
        )
        async with self.sessions.begin() as db:
            db.add(UserMfa(user_id=self.owner, email_enabled=True, revision=2))
        async with self.sessions.begin() as db:
            self.assertTrue(
                await self.auth.reset_password(
                    db,
                    reset.credential,
                    password="a completely different long password",
                    now=self.now,
                )
            )
        async with self.sessions.begin() as db:
            self.assertFalse(
                await self.auth.reset_password(
                    db, reset.credential, password=PASSWORD, now=self.now
                )
            )
            self.assertTrue((await db.get(UserMfa, self.owner)).email_enabled)
            with self.assertRaises(AuthenticationError):
                await authenticate_session(db, session.credential, now=self.now)
            user = await db.get(User, self.owner)
            self.assertFalse((await check_password(PASSWORD, user.hashed_password))[0])

    async def test_address_limits_are_durable_and_missing_account_does_not_get_mail(
        self,
    ):
        for _ in range(4):
            await self.start("password_reset")
        self.assertEqual(len(self.tx_ids), 3)
        async with self.sessions() as db:
            self.assertEqual(
                await db.scalar(
                    select(func.count())
                    .select_from(AuthEmailOutbox)
                    .where(AuthEmailOutbox.transaction_id.in_(self.tx_ids))
                ),
                0,
            )
        # A reconstructed service/process uses the same durable budget.
        recreated = EmailAuth(self.keys)
        async with self.sessions.begin() as db:
            grant = await recreated.start_email(
                db,
                self.email.upper(),
                purpose="signup",
                full_name="Test",
                client_ip="another-ip",
                now=self.now,
            )
            self.assertIsNone(
                await db.scalar(
                    select(AuthTransaction).where(
                        AuthTransaction.token_digest
                        == digest(grant.credential, prefix="ft")
                    )
                )
            )

    async def test_outbox_delivery_is_single_claim_and_scrubs_secrets(self):
        await self.start()
        sender = Mock()
        results = await asyncio.gather(
            dispatch_one(self.sessions, self.keys, sender=sender, now=self.now),
            dispatch_one(self.sessions, self.keys, sender=sender, now=self.now),
        )
        self.assertEqual(sum(results), 1)
        sender.assert_called_once()
        self.assertEqual(sender.call_args.kwargs, {"kind": "auth"})
        async with self.sessions() as db:
            row = await db.scalar(
                select(AuthEmailOutbox).where(
                    AuthEmailOutbox.transaction_id == self.tx_ids[0]
                )
            )
            self.assertEqual(
                (row.status, row.attempts, row.payload_ciphertext), ("sent", 1, b"")
            )

    async def test_delivery_failure_no_retry_and_context_cleanup(
        self,
    ):
        await self.start()
        sender = Mock(side_effect=EmailDeliveryError("DELIVERY_UNCERTAIN"))
        self.assertTrue(
            await dispatch_one(self.sessions, self.keys, sender=sender, now=self.now)
        )
        self.assertFalse(
            await dispatch_one(self.sessions, self.keys, sender=sender, now=self.now)
        )
        sender.assert_called_once()
        await expire_payloads(self.sessions, now=self.now + timedelta(minutes=11))
        async with self.sessions() as db:
            tx = await db.get(AuthTransaction, self.tx_ids[0])
            self.assertIsNone(tx.context_ciphertext)
            self.assertIsNone(tx.context_key_id)

    async def test_concurrent_code_consumption_has_one_winner(self):
        grant = await self.start()
        code = (await self.payload(grant))["code"]
        results = await asyncio.gather(
            self.verify(grant, code), self.verify(grant, code)
        )
        self.assertEqual(sum(results), 1)

    async def test_password_change_requires_fresh_proof_and_current_password(self):
        _, primary = await self.signup()
        async with self.sessions.begin() as db:
            session = await complete_sign_in(db, primary.credential, now=self.now)
        async with self.sessions.begin() as db:
            self.assertFalse(
                await self.auth.change_password(
                    db,
                    session.credential,
                    current_password=PASSWORD,
                    password="new long and different password",
                    now=self.now + timedelta(minutes=6),
                )
            )
            self.assertFalse(
                await self.auth.change_password(
                    db,
                    session.credential,
                    current_password="wrong",
                    password="new long and different password",
                    now=self.now,
                )
            )
        async with self.sessions.begin() as db:
            self.assertTrue(
                await self.auth.change_password(
                    db,
                    session.credential,
                    current_password=PASSWORD,
                    password="new long and different password",
                    now=self.now,
                )
            )
        async with self.sessions.begin() as db:
            with self.assertRaises(AuthenticationError):
                await authenticate_session(db, session.credential, now=self.now)
        sender = Mock()
        # Consumed signup mail is cancelled; the notice has no OTP or session token.
        for _ in range(3):
            await dispatch_one(self.sessions, self.keys, sender=sender, now=self.now)
        sender.assert_called_once()
        message = sender.call_args.args[0]
        self.assertIn("password was changed", message.get_content())
        self.assertNotIn(session.credential, message.get_content())

    async def test_email_only_account_can_add_password_after_recent_sign_in(self):
        _, primary = await self.signup(password=None, defer=True)
        async with self.sessions.begin() as db:
            session = await complete_sign_in(db, primary.credential, now=self.now)
        async with self.sessions.begin() as db:
            self.assertTrue(
                await self.auth.change_password(
                    db,
                    session.credential,
                    current_password=None,
                    password=PASSWORD,
                    now=self.now,
                )
            )

    async def test_security_version_change_invalidates_reset_proof(
        self,
    ):
        await self.signup()
        reset = await self.start("password_reset")
        code = (await self.payload(reset))["code"]
        async with self.sessions.begin() as db:
            user = await db.get(User, self.owner)
            user.security_version += 1
        self.assertFalse(await self.verify(reset, code, "password_reset"))

    async def test_two_verified_registrations_cannot_create_duplicate_accounts(self):
        first, second = await self.start(), await self.start()
        for grant in (first, second):
            self.assertTrue(
                await self.verify(grant, (await self.payload(grant))["code"])
            )

        async def finish(grant):
            async with self.sessions.begin() as db:
                return await self.auth.finish_signup(
                    db,
                    grant.credential,
                    password=None,
                    defer_password=True,
                    now=self.now,
                )

        results = await asyncio.gather(finish(first), finish(second))
        self.assertEqual(sum(r is not None for r in results), 1)
        async with self.sessions() as db:
            self.assertEqual(
                await db.scalar(
                    select(func.count())
                    .select_from(User)
                    .where(User.email == self.email)
                ),
                1,
            )

    async def test_correct_fifth_attempt_can_complete_signup(self):
        grant = await self.start()
        code = (await self.payload(grant))["code"]
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(4):
            self.assertFalse(await self.verify(grant, wrong))
        self.assertTrue(await self.verify(grant, code))
        async with self.sessions.begin() as db:
            self.assertIsNotNone(
                await self.auth.finish_signup(
                    db,
                    grant.credential,
                    password=None,
                    defer_password=True,
                    now=self.now,
                )
            )

    async def test_expired_or_already_claimed_mail_is_not_sent(self):
        await self.start()
        async with self.sessions.begin() as db:
            mail = await db.scalar(
                select(AuthEmailOutbox).where(
                    AuthEmailOutbox.transaction_id == self.tx_ids[0]
                )
            )
            mail.status, mail.attempts = (
                "sending",
                1,
            )  # crash after claim, before outcome
        sender = Mock()
        self.assertFalse(
            await dispatch_one(self.sessions, self.keys, sender=sender, now=self.now)
        )
        self.assertEqual(
            await expire_payloads(self.sessions, now=self.now + timedelta(minutes=11)),
            1,
        )
        sender.assert_not_called()
        await self.start()
        self.assertTrue(
            await dispatch_one(
                self.sessions,
                self.keys,
                sender=sender,
                now=self.now + timedelta(minutes=11),
            )
        )
        sender.assert_not_called()
