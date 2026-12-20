"""Account changes require recent primary and enrolled-factor assurance."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import select

from app.models.owned_auth import AuthTransaction
from app.services.owned_email_auth import EmailAuth, RestrictedGrant, canonical_email
from app.services.owned_mfa import MfaService
from app.services.owned_sessions import (
    authenticate_session,
    digest,
    new_credential,
    revoke_all_sessions,
)


class OwnedAccount:
    def __init__(self, keys, *, client_ip="shared-mfa-preview"):
        self.keys = keys
        self.email = EmailAuth(keys)
        self.mfa = MfaService(keys, client_ip=client_ip)

    async def start_email_change(self, db, session, email, password=None, *, now=None):
        now = now or datetime.now(UTC)
        email = canonical_email(email)
        # Admission locks precede user locks, matching signup and MFA mail flows.
        await authenticate_session(db, session, now=now, touch=False)
        if not await self.mfa._mail_budget(db, email, now):
            return None
        user = await self.mfa._sensitive(db, session, password, now)
        if user is None or email == user.email:
            return None
        token = new_credential("ft")
        tx = AuthTransaction(
            id=uuid4(),
            user_id=user.id,
            purpose="email_change",
            token_digest=digest(token, prefix="ft"),
            security_version=user.security_version,
            created_at=now,
            expires_at=now + timedelta(minutes=10),
        )
        tx.context_ciphertext, tx.context_key_id = self.keys.seal(
            {"email": email, "session": digest(session, prefix="fs")},
            purpose="transaction",
            row_id=tx.id,
        )
        db.add(tx)
        await db.flush()
        # Avoid revealing whether another owner uses the requested email.
        if await self.email._user_by_email(db, email) is None:
            await self.email._queue_code(db, tx, "email_change", email, now)
        return RestrictedGrant(token, tx.expires_at)

    async def confirm_email_change(self, db, session, transaction, code, *, now=None):
        now = now or datetime.now(UTC)
        owner = await authenticate_session(db, session, now=now, touch=False)
        # Read the destination before locking the user and transaction.
        peek = await db.scalar(
            select(AuthTransaction).where(
                AuthTransaction.token_digest == digest(transaction, prefix="ft")
            )
        )
        if (
            peek is None
            or peek.purpose != "email_change"
            or peek.user_id != owner.id
            or peek.context_ciphertext is None
        ):
            return False
        context = self.keys.open(
            peek.context_ciphertext,
            peek.context_key_id,
            purpose="transaction",
            row_id=peek.id,
        )
        await self.email._lock(db, self.keys.bucket("identity:" + context["email"]))
        tx, user = await self.email._load(db, transaction, now)
        if (
            tx is None
            or user is None
            or context["session"] != digest(session, prefix="fs")
        ):
            return False
        await authenticate_session(db, session, now=now, touch=False)
        if not await self.mfa._email_code(db, tx, "email_change", code, now):
            tx.failed_attempts += 1
            return False
        if await self.email._user_by_email(db, context["email"]) is not None:
            return False
        await self.email._security_notice(
            db,
            user,
            "Your Folio email changed. Contact support if this was not you.",
            now,
        )
        user.email, user.email_verified_at = context["email"], now
        await revoke_all_sessions(db, user.id)
        await self.email._security_notice(
            db, user, "This is now your verified Folio account email.", now
        )
        tx.consumed_at, tx.context_ciphertext, tx.context_key_id = now, None, None
        return True

    async def delete_account(self, db, session, password=None, *, now=None):
        now = now or datetime.now(UTC)
        user = await self.mfa._sensitive(db, session, password, now)
        if user is None:
            return False
        await revoke_all_sessions(db, user.id)
        user.is_active, user.deletion_requested_at = False, now
        return True
