"""Owned email and password lifecycle, exposed only through the gated BFF.

Every operation requires a caller-owned DB transaction which MUST COMMIT even when
the returned proof is invalid: failed-attempt and admission counters are durable.
Unexpected errors roll back normally. Never turn a rejected result into an exception
inside the transaction. Restricted grants are not API/session credentials.
"""

import hmac
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

from email_validator import validate_email
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AuthenticationError
from app.models.bot import Bot
from app.models.owned_auth import (
    AuthChallenge,
    AuthEmailOutbox,
    AuthSecurityEvent,
    AuthTransaction,
    UserMfa,
)
from app.models.user import User
from app.services.owned_auth_crypto import AuthKeys
from app.services.owned_passwords import check_password, make_password
from app.services.owned_sessions import (
    authenticate_recent_session,
    digest,
    new_credential,
    revoke_all_sessions,
)
from app.services.subscriptions import start_trial

EmailPurpose = Literal["signup", "email_login", "password_reset"]
PURPOSES = {
    "signup": ("signup", "email_verify"),
    "email_login": ("sign_in", "email_login"),
    "password_reset": ("password_reset", "password_reset"),
}
LIFETIME = timedelta(minutes=10)
SIGN_IN_LIFETIME = timedelta(minutes=5)
MAX_ATTEMPTS = 5


@dataclass(frozen=True)
class RestrictedGrant:
    credential: str = field(repr=False)
    expires_at: datetime


def canonical_email(value: str) -> str:
    return validate_email(value, check_deliverability=False).normalized.lower()


def usable(user: User | None) -> bool:
    return bool(
        user
        and user.is_active
        and user.deletion_requested_at is None
        and user.email_verified_at is not None
    )


class EmailAuth:
    def __init__(self, keys: AuthKeys):
        self.keys = keys

    async def _lock(self, db: AsyncSession, bucket: UUID):
        # Transaction-scoped and shared by all processes; no Redis fail-open path.
        lock_id = int.from_bytes(bucket.bytes[:8], "big", signed=True)
        await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_id})

    async def _admit(self, db, scopes, *, action, now, window=timedelta(hours=1)):
        buckets = sorted(
            (self.keys.bucket(action + ":" + scope), limit) for scope, limit in scopes
        )
        for bucket, _ in buckets:
            await self._lock(db, bucket)
        for bucket, limit in buckets:
            count = await db.scalar(
                select(func.count())
                .select_from(AuthSecurityEvent)
                .where(
                    AuthSecurityEvent.event_type == action,
                    AuthSecurityEvent.correlation_id == bucket,
                    AuthSecurityEvent.created_at > now - window,
                )
            )
            if count >= limit:
                return False
        for bucket, _ in buckets:
            db.add(
                AuthSecurityEvent(
                    event_type=action,
                    succeeded=True,
                    correlation_id=bucket,
                    created_at=now,
                )
            )
        await db.flush()
        return True

    async def _user_by_email(self, db, email):
        # Existing data predates canonicalization; never permit a case-only duplicate.
        return await db.scalar(select(User).where(func.lower(User.email) == email))

    async def _load(self, db, credential, now):
        try:
            fingerprint = digest(credential, prefix="ft")
        except AuthenticationError:
            return None, None
        owner = await db.scalar(
            select(AuthTransaction.user_id).where(
                AuthTransaction.token_digest == fingerprint
            )
        )
        user = None
        if owner is not None:
            user = await db.scalar(
                select(User)
                .where(User.id == owner)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        tx = await db.scalar(
            select(AuthTransaction)
            .where(AuthTransaction.token_digest == fingerprint)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            tx is None
            or tx.consumed_at is not None
            or tx.created_at > now
            or tx.expires_at <= now
            or tx.failed_attempts >= MAX_ATTEMPTS
            or (tx.locked_until is not None and tx.locked_until > now)
            or (
                owner is not None
                and (not usable(user) or tx.security_version != user.security_version)
            )
        ):
            return None, None
        return tx, user

    async def start_email(
        self,
        db,
        email: str,
        *,
        purpose: EmailPurpose,
        client_ip: str,
        full_name: str = "",
        now=None,
    ) -> RestrictedGrant:
        """Same grant shape for missing/colliding/throttled accounts. No mail inline."""
        now = now or datetime.now(UTC)
        email = canonical_email(email)
        tx_purpose, challenge_purpose = PURPOSES[purpose]
        lifetime = SIGN_IN_LIFETIME if purpose == "email_login" else LIFETIME
        token = new_credential("ft")
        grant = RestrictedGrant(token, now + lifetime)
        if not await self._admit(
            db,
            [("global", 100), ("email:" + email, 3), ("ip:" + client_ip, 10)],
            action="email_admission",
            now=now,
        ):
            return grant
        user = await self._user_by_email(db, email)
        allowed = user is None if purpose == "signup" else usable(user)
        if purpose == "signup" and (not full_name.strip() or len(full_name) > 255):
            raise ValueError("Provide a name of at most 255 characters")
        tx = AuthTransaction(
            id=uuid4(),
            user_id=user.id if allowed and user else None,
            purpose=tx_purpose,
            token_digest=digest(token, prefix="ft"),
            security_version=user.security_version if allowed and user else 0,
            created_at=now,
            expires_at=grant.expires_at,
        )
        tx.context_ciphertext, tx.context_key_id = self.keys.seal(
            {"email": email, "full_name": full_name.strip(), "eligible": allowed},
            purpose="transaction",
            row_id=tx.id,
        )
        db.add(tx)
        await db.flush()
        # Deliberately no account/trial/workspace for an unverified registration.
        if allowed:
            await self._queue_code(db, tx, challenge_purpose, email, now)
        return grant

    async def _queue_code(self, db, tx, purpose, email, now, challenge=None):
        code = f"{secrets.randbelow(1_000_000):06d}"
        if challenge is None:
            challenge = AuthChallenge(
                id=uuid4(),
                transaction_id=tx.id,
                purpose=purpose,
                generation=1,
                failed_attempts=0,
                created_at=now,
                expires_at=tx.expires_at,
                next_send_at=now,
            )
            db.add(challenge)
        else:
            challenge.generation += 1
        challenge.code_digest = self.keys.code_digest(
            code, purpose=purpose, row_id=challenge.id, key_id=self.keys.active_id
        )
        challenge.hash_key_id = self.keys.active_id
        challenge.next_send_at = now + timedelta(seconds=60)
        await db.flush()
        # Invalidate unsent prior generations without resetting aggregate attempts.
        rows = (
            await db.scalars(
                select(AuthEmailOutbox)
                .where(
                    AuthEmailOutbox.challenge_id == challenge.id,
                    AuthEmailOutbox.status == "pending",
                )
                .with_for_update()
            )
        ).all()
        for old in rows:
            old.status, old.payload_ciphertext = "cancelled", b""
        mail = AuthEmailOutbox(
            id=uuid4(),
            transaction_id=tx.id,
            user_id=tx.user_id,
            challenge_id=challenge.id,
            dedupe_id=uuid4(),
            template=purpose,
            status="pending",
            attempts=0,
            created_at=now,
            expires_at=tx.expires_at,
            next_attempt_at=now,
        )
        mail.payload_ciphertext, mail.payload_key_id = self.keys.seal(
            {"email": email, "code": code, "generation": challenge.generation},
            purpose="mail",
            row_id=mail.id,
        )
        db.add(mail)
        await db.flush()
        return mail

    async def resend(
        self, db, credential: str, *, purpose: EmailPurpose, client_ip: str, now=None
    ) -> bool:
        now = now or datetime.now(UTC)
        # Admission before user/transaction locks avoids mail/user lock inversion.
        try:
            fingerprint = digest(credential, prefix="ft")
        except AuthenticationError:
            return False
        peek = await db.scalar(
            select(AuthTransaction).where(AuthTransaction.token_digest == fingerprint)
        )
        if peek is None or peek.context_ciphertext is None or peek.expires_at <= now:
            return False
        context = self.keys.open(
            peek.context_ciphertext,
            peek.context_key_id,
            purpose="transaction",
            row_id=peek.id,
        )
        from app.models.owned_auth import AuthChallenge

        pending = await db.scalar(
            select(AuthChallenge).where(AuthChallenge.transaction_id == peek.id)
        )
        if (
            pending is None
            or pending.next_send_at > now
            or pending.consumed_at is not None
        ):
            return False
        if not await self._admit(
            db,
            [
                ("global", 100),
                ("email:" + context["email"], 3),
                ("ip:" + client_ip, 10),
            ],
            action="email_admission",
            now=now,
        ):
            return False
        tx, _ = await self._load(db, credential, now)
        tx_purpose, challenge_purpose = PURPOSES[purpose]
        if tx is None or tx.purpose != tx_purpose or tx.primary_verified_at is not None:
            return False
        challenge = await db.scalar(
            select(AuthChallenge)
            .where(
                AuthChallenge.transaction_id == tx.id,
                AuthChallenge.purpose == challenge_purpose,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if challenge is None or challenge.consumed_at or challenge.next_send_at > now:
            return False
        await self._queue_code(
            db, tx, challenge_purpose, context["email"], now, challenge
        )
        return True

    async def verify_code(
        self, db, credential: str, code: str, *, purpose: EmailPurpose, now=None
    ) -> bool:
        now = now or datetime.now(UTC)
        tx, user = await self._load(db, credential, now)
        tx_purpose, challenge_purpose = PURPOSES[purpose]
        if tx is None or tx.purpose != tx_purpose or tx.primary_verified_at is not None:
            return False
        challenge = await db.scalar(
            select(AuthChallenge)
            .where(
                AuthChallenge.transaction_id == tx.id,
                AuthChallenge.purpose == challenge_purpose,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            challenge is None
            or challenge.consumed_at is not None
            or challenge.expires_at <= now
            or challenge.failed_attempts >= MAX_ATTEMPTS
        ):
            return False
        valid_shape = (
            isinstance(code, str)
            and len(code) == 6
            and code.isascii()
            and code.isdigit()
        )
        candidate = self.keys.code_digest(
            code if valid_shape else "invalid",
            purpose=challenge_purpose,
            row_id=challenge.id,
            key_id=challenge.hash_key_id,
        )
        if not valid_shape or not hmac.compare_digest(candidate, challenge.code_digest):
            tx.failed_attempts += 1
            challenge.failed_attempts += 1
            return False
        challenge.consumed_at = now
        tx.primary_verified_at = now
        if purpose == "email_login":
            if not usable(user):
                return False
            mfa = await db.get(UserMfa, user.id, populate_existing=True)
            tx.primary_method, tx.mfa_revision = (
                "email_code",
                mfa.revision if mfa else 0,
            )
        db.add(
            AuthSecurityEvent(
                user_id=tx.user_id,
                event_type=challenge_purpose,
                succeeded=True,
                created_at=now,
            )
        )
        return True

    async def finish_signup(
        self,
        db,
        credential: str,
        *,
        password: str | None,
        defer_password: bool = False,
        now=None,
    ) -> RestrictedGrant | None:
        now = now or datetime.now(UTC)
        tx, _ = await self._load(db, credential, now)
        if (
            tx is None
            or tx.purpose != "signup"
            or tx.primary_verified_at is None
            or (password is None and not defer_password)
            or (password is not None and defer_password)
        ):
            return None
        context = self.keys.open(
            tx.context_ciphertext,
            tx.context_key_id,
            purpose="transaction",
            row_id=tx.id,
        )
        await self._lock(db, self.keys.bucket("identity:" + context["email"]))
        if not context["eligible"] or await self._user_by_email(db, context["email"]):
            return None
        hashed = await make_password(password) if password is not None else None
        user = User(
            email=context["email"],
            full_name=context["full_name"],
            hashed_password=hashed,
            email_verified_at=tx.primary_verified_at,
            password_changed_at=now if hashed else None,
            security_version=0,
        )
        db.add(user)
        await db.flush()
        await start_trial(db, user)
        db.add(Bot(user_id=user.id))
        tx.consumed_at, tx.context_ciphertext, tx.context_key_id = now, None, None
        return await self._primary_grant(db, user, "email_code", now)

    async def _primary_grant(self, db, user, method, now):
        token = new_credential("ft")
        mfa = await db.get(UserMfa, user.id, populate_existing=True)
        tx = AuthTransaction(
            user_id=user.id,
            purpose="sign_in",
            token_digest=digest(token, prefix="ft"),
            security_version=user.security_version,
            primary_method=method,
            primary_verified_at=now,
            mfa_revision=mfa.revision if mfa else 0,
            created_at=now,
            expires_at=now + SIGN_IN_LIFETIME,
        )
        db.add(tx)
        await db.flush()
        return RestrictedGrant(token, tx.expires_at)

    async def password_login(
        self, db, email: str, password: str, *, client_ip: str, now=None
    ) -> RestrictedGrant | None:
        now = now or datetime.now(UTC)
        email = canonical_email(email)
        if not await self._admit(
            db,
            [("global", 200), ("email:" + email, 10), ("ip:" + client_ip, 50)],
            action="password_admission",
            now=now,
            window=timedelta(minutes=15),
        ):
            return None
        user = await db.scalar(
            select(User)
            .where(func.lower(User.email) == email)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        valid, upgraded = await check_password(
            password, user.hashed_password if usable(user) else None
        )
        if not valid or not usable(user):
            return None
        if upgraded:
            user.hashed_password = upgraded
        return await self._primary_grant(db, user, "password", now)

    async def reset_password(
        self, db, credential: str, *, password: str, now=None
    ) -> bool:
        """Reset changes the password, never MFA policy or session assurance."""
        now = now or datetime.now(UTC)
        tx, user = await self._load(db, credential, now)
        if (
            tx is None
            or tx.purpose != "password_reset"
            or tx.primary_verified_at is None
            or not usable(user)
        ):
            return False
        hashed = await make_password(password)
        user.hashed_password, user.password_changed_at = hashed, now
        await revoke_all_sessions(db, user.id)
        await self._security_notice(db, user, "Your Folio password was reset.", now)
        tx.consumed_at, tx.context_ciphertext, tx.context_key_id = now, None, None
        db.add(
            AuthSecurityEvent(
                user_id=user.id,
                event_type="password_reset_completed",
                succeeded=True,
                created_at=now,
            )
        )
        return True

    async def _security_notice(self, db, user, body, now):
        mail = AuthEmailOutbox(
            id=uuid4(),
            user_id=user.id,
            dedupe_id=uuid4(),
            template="security_notice",
            status="pending",
            attempts=0,
            created_at=now,
            expires_at=now + timedelta(hours=24),
            next_attempt_at=now,
        )
        mail.payload_ciphertext, mail.payload_key_id = self.keys.seal(
            {"email": user.email, "body": body},
            purpose="mail",
            row_id=mail.id,
        )
        db.add(mail)

    async def change_password(
        self,
        db,
        session_credential: str,
        *,
        current_password: str | None,
        password: str,
        now=None,
    ) -> bool:
        """Fresh full-session proof, plus current password when configured.

        Email/Google-only accounts may add a password after recent full sign-in.
        Existing MFA must already have been satisfied recently. Success revokes
        all sessions including this one and requires a new sign-in.
        """
        now = now or datetime.now(UTC)
        try:
            user = await authenticate_recent_session(db, session_credential, now=now)
        except AuthenticationError:
            return False
        if not await self._admit(
            db,
            [("user:" + str(user.id), 5)],
            action="password_change_admission",
            now=now,
            window=timedelta(minutes=15),
        ):
            return False
        if user.hashed_password:
            valid, _ = await check_password(current_password, user.hashed_password)
            if not valid:
                return False
        user.hashed_password = await make_password(password)
        user.password_changed_at = now
        await revoke_all_sessions(db, user.id)
        await self._security_notice(db, user, "Your Folio password was changed.", now)
        db.add(
            AuthSecurityEvent(
                user_id=user.id,
                event_type="password_changed",
                succeeded=True,
                created_at=now,
            )
        )
        return True
