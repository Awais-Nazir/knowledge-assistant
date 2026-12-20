"""Revocable opaque sessions, enabled only through the owned-auth BFF.

Only a server-verified, unconsumed sign-in transaction can issue a session.
Callers own the DB transaction: consumption and session insertion must commit together.
"""

import hashlib
import hmac
import re
import secrets
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AuthenticationError
from app.models.owned_auth import AuthSession, AuthTransaction, UserMfa
from app.models.user import RefreshToken, User

IDLE_LIFETIME = timedelta(hours=12)
ABSOLUTE_LIFETIME = timedelta(days=7)
MAX_SIGN_IN_ATTEMPTS = 5
TOKEN = re.compile(r"^(fs|ft)_[A-Za-z0-9_-]{43}$")


@dataclass(frozen=True)
class SessionGrant:
    session_id: uuid.UUID
    credential: str = field(repr=False)
    expires_at: datetime


def digest(credential: str, *, prefix: str) -> str:
    if not TOKEN.fullmatch(credential) or not credential.startswith(prefix + "_"):
        raise AuthenticationError("Invalid authentication credential")
    return hashlib.sha256(credential.encode("ascii")).hexdigest()


def new_credential(prefix: str) -> str:
    if prefix not in {"fs", "ft"}:
        raise ValueError("Unsupported authentication namespace")
    return prefix + "_" + secrets.token_urlsafe(32)


def csrf_proof(credential: str) -> str:
    digest(credential, prefix="fs")
    return hmac.new(
        credential.encode("ascii"), b"folio-owner-csrf-v1", hashlib.sha256
    ).hexdigest()


def check_browser_mutation(
    credential: str, *, origin: str | None, trusted_origin: str, proof: str | None
) -> None:
    """Exact Origin and session-bound proof, in addition to session authorization.

    trusted_origin is server configuration, never an incoming forwarded Host header.
    The future BFF must call this guard before owner mutations, not public widgets.
    """
    target = urlsplit(trusted_origin)
    if (
        target.scheme not in {"http", "https"}
        or not target.netloc
        or target.username is not None
        or target.password is not None
        or target.path
        or target.query
        or target.fragment
    ):
        raise ValueError("Configure one exact trusted browser origin")
    if (
        origin != trusted_origin
        or not isinstance(proof, str)
        or not re.fullmatch(r"[a-f0-9]{64}", proof)
        or not hmac.compare_digest(proof, csrf_proof(credential))
    ):
        raise AuthenticationError("Browser request verification failed")


def factor_matches(mfa: UserMfa | None, method: str | None) -> bool:
    if mfa is None or not (mfa.totp_enabled or mfa.email_enabled):
        return method is None
    return (
        method == "recovery"
        or (method == "totp" and mfa.totp_enabled)
        or (method == "email" and mfa.email_enabled)
    )


async def complete_sign_in(
    db: AsyncSession, transaction_credential: str, *, now: datetime | None = None
) -> SessionGrant:
    now = now or datetime.now(UTC)
    fingerprint = digest(transaction_credential, prefix="ft")
    # All future factor/credential mutations take the same user -> transaction order.
    owner_id = await db.scalar(
        select(AuthTransaction.user_id).where(
            AuthTransaction.token_digest == fingerprint
        )
    )
    if owner_id is None:
        raise AuthenticationError("Sign-in is unavailable or expired")
    user = await db.scalar(
        select(User)
        .where(User.id == owner_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    transaction = await db.scalar(
        select(AuthTransaction)
        .where(AuthTransaction.token_digest == fingerprint)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if (
        user is None
        or not user.is_active
        or user.deletion_requested_at is not None
        or user.email_verified_at is None
        or transaction is None
        or transaction.user_id != user.id
        or transaction.purpose != "sign_in"
        or transaction.consumed_at is not None
        or transaction.created_at > now
        or transaction.expires_at <= now
        or transaction.failed_attempts >= MAX_SIGN_IN_ATTEMPTS
        or (transaction.locked_until is not None and transaction.locked_until > now)
        or transaction.primary_method not in {"password", "email_code", "google"}
        or transaction.primary_verified_at is None
        or not transaction.created_at <= transaction.primary_verified_at <= now
        or transaction.security_version != user.security_version
    ):
        raise AuthenticationError("Sign-in is unavailable or expired")
    mfa = await db.get(UserMfa, user.id, populate_existing=True)
    revision = mfa.revision if mfa else 0
    if transaction.mfa_revision != revision or not factor_matches(
        mfa, transaction.mfa_method
    ):
        raise AuthenticationError("Complete the required verification")
    if transaction.mfa_method is not None and (
        transaction.mfa_verified_at is None
        or not transaction.primary_verified_at <= transaction.mfa_verified_at <= now
        or (
            transaction.primary_method == "email_code"
            and transaction.mfa_method == "email"
        )
    ):
        raise AuthenticationError("Complete an independent verification method")

    credential = new_credential("fs")
    session = AuthSession(
        user_id=user.id,
        token_digest=digest(credential, prefix="fs"),
        security_version=user.security_version,
        mfa_revision=revision,
        primary_method=transaction.primary_method,
        primary_verified_at=transaction.primary_verified_at,
        mfa_method=transaction.mfa_method,
        mfa_verified_at=transaction.mfa_verified_at,
        created_at=now,
        last_seen_at=now,
        idle_expires_at=now + IDLE_LIFETIME,
        expires_at=now + ABSOLUTE_LIFETIME,
    )
    db.add(session)
    transaction.consumed_at = now
    await db.flush()
    return SessionGrant(session.id, credential, session.expires_at)


async def authenticate_session(
    db: AsyncSession,
    credential: str,
    *,
    now: datetime | None = None,
    touch: bool = True,
) -> User:
    now = now or datetime.now(UTC)
    session = await db.scalar(
        select(AuthSession)
        .where(AuthSession.token_digest == digest(credential, prefix="fs"))
        .execution_options(populate_existing=True)
    )
    if (
        session is None
        or session.revoked_at is not None
        or session.created_at > now
        or session.expires_at <= now
        or session.idle_expires_at <= now
    ):
        raise AuthenticationError("Session expired; sign in again")
    user = await db.get(User, session.user_id, populate_existing=True)
    if (
        user is None
        or not user.is_active
        or user.deletion_requested_at is not None
        or user.email_verified_at is None
        or user.security_version != session.security_version
    ):
        raise AuthenticationError("Session expired; sign in again")
    mfa = await db.get(UserMfa, user.id, populate_existing=True)
    if session.mfa_revision != (mfa.revision if mfa else 0) or not factor_matches(
        mfa, session.mfa_method
    ):
        raise AuthenticationError("Security settings changed; sign in again")
    if touch and now - session.last_seen_at >= timedelta(minutes=1):
        # Conditional update cannot restore revocation or extend absolute expiry.
        await db.execute(
            update(AuthSession)
            .where(
                AuthSession.id == session.id,
                AuthSession.revoked_at.is_(None),
                AuthSession.last_seen_at < now,
            )
            .values(
                last_seen_at=now,
                idle_expires_at=min(now + IDLE_LIFETIME, session.expires_at),
            )
        )
    return user


async def revoke_session(db: AsyncSession, credential: str) -> None:
    fingerprint = digest(credential, prefix="fs")
    await db.execute(
        update(AuthSession)
        .where(
            AuthSession.token_digest == fingerprint, AuthSession.revoked_at.is_(None)
        )
        .values(revoked_at=datetime.now(UTC))
    )


async def revoke_all_sessions(db: AsyncSession, user_id: uuid.UUID) -> None:
    user = await db.scalar(
        select(User)
        .where(User.id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if user is None:
        return
    user.security_version += 1
    await db.execute(
        update(AuthSession)
        .where(AuthSession.user_id == user_id, AuthSession.revoked_at.is_(None))
        .values(revoked_at=datetime.now(UTC))
    )
    await db.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user_id)
        .values(is_revoked=True)
    )


async def authenticate_recent_session(
    db: AsyncSession, credential: str, *, now: datetime | None = None
) -> User:
    """Lock user before session activity/revocation; require recent full assurance."""
    now = now or datetime.now(UTC)
    fingerprint = digest(credential, prefix="fs")
    owner_id = await db.scalar(
        select(AuthSession.user_id).where(AuthSession.token_digest == fingerprint)
    )
    if owner_id is None:
        raise AuthenticationError("Sign in again before changing security settings")
    await db.scalar(
        select(User)
        .where(User.id == owner_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    user = await authenticate_session(db, credential, now=now)
    session = await db.scalar(
        select(AuthSession)
        .where(AuthSession.token_digest == fingerprint)
        .execution_options(populate_existing=True)
    )
    mfa = await db.get(UserMfa, user.id, populate_existing=True)
    cutoff = now - timedelta(minutes=5)
    if session.primary_verified_at < cutoff or (
        mfa
        and (mfa.totp_enabled or mfa.email_enabled)
        and (session.mfa_verified_at is None or session.mfa_verified_at < cutoff)
    ):
        raise AuthenticationError("Sign in again before changing security settings")
    return user
