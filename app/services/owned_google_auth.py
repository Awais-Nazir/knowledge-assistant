"""Inactive direct-Google lifecycle. Caller cannot submit an identity or ID token.

The BFF must keep the browser credential in a host-only HttpOnly cookie, enforce
Origin/CSRF on start/link/unlink, and clear the preauth cookie after callback.
Callback checks state + browser binding and commits consumption before external I/O.
"""

import hmac
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import uuid4

from sqlalchemy import func, select

from app.core.exceptions import AuthenticationError
from app.models.bot import Bot
from app.models.owned_auth import AuthIdentity, AuthSecurityEvent, AuthTransaction
from app.models.user import User
from app.services.owned_auth_crypto import AuthKeys
from app.services.owned_email_auth import EmailAuth, RestrictedGrant, usable
from app.services.owned_google_provider import ISSUER, GoogleProvider
from app.services.owned_passwords import check_password
from app.services.owned_sessions import (
    authenticate_recent_session,
    digest,
    new_credential,
    revoke_all_sessions,
)
from app.services.subscriptions import start_trial

LIFETIME = timedelta(minutes=5)


@dataclass(frozen=True)
class GoogleStart:
    browser_credential: str = field(repr=False)
    authorization_url: str = field(repr=False)
    expires_at: datetime


@dataclass(frozen=True)
class GoogleResult:
    status: Literal[
        "sign_in",
        "linked",
        "link_required",
        "email_verification_required",
        "identity_in_use",
        "cancelled",
        "failed",
    ]
    sign_in: RestrictedGrant | None = field(default=None, repr=False)


class GoogleAuth:
    def __init__(self, sessions, keys: AuthKeys, provider: GoogleProvider):
        self.sessions, self.keys, self.provider = sessions, keys, provider
        self.email_auth = EmailAuth(keys)

    async def start(
        self, *, client_ip: str, mode="sign_in", session_credential=None, now=None
    ) -> GoogleStart | None:
        if mode not in {"sign_in", "link"}:
            raise ValueError("Unsupported Google flow")
        now = now or datetime.now(UTC)
        async with self.sessions.begin() as db:
            if not await self.email_auth._admit(
                db,
                [("global", 100), ("ip:" + client_ip, 20)],
                action="google_admission",
                now=now,
                window=timedelta(minutes=15),
            ):
                return None
            owner = None
            if mode == "link":
                try:
                    owner = await authenticate_recent_session(
                        db, session_credential or "", now=now
                    )
                except AuthenticationError:
                    return None
            browser = new_credential("ft")
            state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
            tx = AuthTransaction(
                id=uuid4(),
                purpose="google",
                user_id=owner.id if owner else None,
                security_version=owner.security_version if owner else 0,
                token_digest=digest(browser, prefix="ft"),
                created_at=now,
                expires_at=now + LIFETIME,
            )
            tx.context_ciphertext, tx.context_key_id = self.keys.seal(
                {
                    "state": state,
                    "nonce": nonce,
                    "verifier": verifier,
                    "mode": mode,
                    "client_id": self.provider.config.client_id,
                    "redirect_uri": self.provider.config.redirect_uri,
                    "session_digest": digest(session_credential, prefix="fs")
                    if owner
                    else None,
                },
                purpose="google",
                row_id=tx.id,
            )
            db.add(tx)
            return GoogleStart(
                browser,
                self.provider.authorization_url(
                    state=state, nonce=nonce, verifier=verifier
                ),
                tx.expires_at,
            )

    async def callback(
        self,
        browser_credential: str,
        *,
        state: str | None,
        code: str | None = None,
        error: str | None = None,
        session_credential: str | None = None,
        now=None,
    ) -> GoogleResult:
        now = now or datetime.now(UTC)
        try:
            fingerprint = digest(browser_credential, prefix="ft")
        except AuthenticationError:
            return GoogleResult("failed")
        async with self.sessions.begin() as db:
            tx = await db.scalar(
                select(AuthTransaction)
                .where(AuthTransaction.token_digest == fingerprint)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if (
                tx is None
                or tx.purpose != "google"
                or tx.consumed_at is not None
                or tx.created_at > now
                or tx.expires_at <= now
                or tx.failed_attempts >= 5
            ):
                return GoogleResult("failed")
            try:
                context = self.keys.open(
                    tx.context_ciphertext,
                    tx.context_key_id,
                    purpose="google",
                    row_id=tx.id,
                )
            except Exception:
                return GoogleResult("failed")
            if (
                not isinstance(state, str)
                or len(state) != 43
                or not state.isascii()
                or not hmac.compare_digest(state, context["state"])
                or context["client_id"] != self.provider.config.client_id
                or context["redirect_uri"] != self.provider.config.redirect_uri
            ):
                tx.failed_attempts += 1
                return GoogleResult("failed")
            # All outcomes after a valid callback consume the flow, including denial.
            tx.consumed_at, tx.context_ciphertext, tx.context_key_id = now, None, None
            target_owner, target_version = tx.user_id, tx.security_version
            if error is not None:
                return GoogleResult(
                    "cancelled"
                    if error == "access_denied" and code is None
                    else "failed"
                )
            if not isinstance(code, str) or not 1 <= len(code) <= 4096:
                return GoogleResult("failed")
        try:
            identity = await self.provider.exchange(
                code=code,
                verifier=context["verifier"],
                nonce=context["nonce"],
                now=int(now.timestamp()),
            )
        except Exception:
            return GoogleResult("failed")
        # The consumed callback cannot replay after a network timeout or DB failure.
        # Never hold DB locks while calling Google; recheck account/session afterwards.
        finished_at = datetime.now(UTC)
        if finished_at > now + LIFETIME:
            return GoogleResult("failed")
        async with self.sessions.begin() as db:
            # Consistent subject -> user lock order across login/link/unlink.
            await self.email_auth._lock(
                db, self.keys.bucket("google-subject:" + identity.subject)
            )
            existing = await db.scalar(
                select(AuthIdentity).where(
                    AuthIdentity.provider == "google",
                    AuthIdentity.issuer == ISSUER,
                    AuthIdentity.subject == identity.subject,
                )
            )
            if context["mode"] == "link":
                try:
                    if (
                        digest(session_credential or "", prefix="fs")
                        != context["session_digest"]
                    ):
                        return GoogleResult("failed")
                    owner = await authenticate_recent_session(
                        db, session_credential, now=finished_at
                    )
                except AuthenticationError:
                    return GoogleResult("failed")
                if owner.id != target_owner or owner.security_version != target_version:
                    return GoogleResult("failed")
                if existing and existing.user_id != owner.id:
                    return GoogleResult("identity_in_use")
                if existing:
                    return GoogleResult("linked")
                db.add(
                    AuthIdentity(
                        user_id=owner.id,
                        provider="google",
                        issuer=ISSUER,
                        subject=identity.subject,
                    )
                )
                await revoke_all_sessions(db, owner.id)
                await self.email_auth._security_notice(
                    db,
                    owner,
                    "A Google sign-in method was linked to your Folio account.",
                    finished_at,
                )
                db.add(
                    AuthSecurityEvent(
                        user_id=owner.id,
                        event_type="google_linked",
                        succeeded=True,
                        created_at=finished_at,
                    )
                )
                return GoogleResult("linked")
            if existing:
                owner = await db.scalar(
                    select(User)
                    .where(User.id == existing.user_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                if not usable(owner):
                    return GoogleResult("failed")
                # Stable issuer/sub identifies the account. Never overwrite its email.
            else:
                await self.email_auth._lock(
                    db, self.keys.bucket("identity:" + identity.email)
                )
                collision = await db.scalar(
                    select(User.id).where(func.lower(User.email) == identity.email)
                )
                if collision is not None:
                    return GoogleResult("link_required")
                if not identity.authoritative_email:
                    # Verify this address through SES signup, then explicitly link.
                    return GoogleResult("email_verification_required")
                owner = User(
                    email=identity.email,
                    full_name=identity.name,
                    email_verified_at=finished_at,
                    security_version=0,
                )
                db.add(owner)
                await db.flush()
                await start_trial(db, owner)
                db.add(Bot(user_id=owner.id))
                db.add(
                    AuthIdentity(
                        user_id=owner.id,
                        provider="google",
                        issuer=ISSUER,
                        subject=identity.subject,
                    )
                )
            grant = await self.email_auth._primary_grant(
                db, owner, "google", finished_at
            )
            db.add(
                AuthSecurityEvent(
                    user_id=owner.id,
                    event_type="google_primary_verified",
                    succeeded=True,
                    created_at=finished_at,
                )
            )
            return GoogleResult("sign_in", grant)

    async def unlink(
        self,
        session_credential: str,
        *,
        subject: str,
        current_password: str | None = None,
        now=None,
    ) -> bool:
        now = now or datetime.now(UTC)
        if not isinstance(subject, str) or not 1 <= len(subject) <= 255:
            return False
        async with self.sessions.begin() as db:
            await self.email_auth._lock(
                db, self.keys.bucket("google-subject:" + subject)
            )
            try:
                owner = await authenticate_recent_session(
                    db, session_credential, now=now
                )
            except AuthenticationError:
                return False
            identity = await db.scalar(
                select(AuthIdentity).where(
                    AuthIdentity.provider == "google",
                    AuthIdentity.issuer == ISSUER,
                    AuthIdentity.subject == subject,
                    AuthIdentity.user_id == owner.id,
                )
            )
            if identity is None:
                return False
            other = await db.scalar(
                select(AuthIdentity.id).where(
                    AuthIdentity.user_id == owner.id, AuthIdentity.id != identity.id
                )
            )
            # Do not assume mail delivery alone is an operational replacement.
            if other is None:
                if not owner.hashed_password:
                    return False
                if not await self.email_auth._admit(
                    db,
                    [("user:" + str(owner.id), 5)],
                    action="google_unlink_admission",
                    now=now,
                    window=timedelta(minutes=15),
                ):
                    return False
                valid, _ = await check_password(current_password, owner.hashed_password)
                if not valid:
                    return False
            await db.delete(identity)
            await revoke_all_sessions(db, owner.id)
            await self.email_auth._security_notice(
                db,
                owner,
                "A Google sign-in method was removed from your Folio account.",
                now,
            )
            db.add(
                AuthSecurityEvent(
                    user_id=owner.id,
                    event_type="google_unlinked",
                    succeeded=True,
                    created_at=now,
                )
            )
            return True
