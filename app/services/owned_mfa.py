"""Owned MFA domain. Caller commits normal failures to preserve attempt counters.

All factor/code changes lock user -> transaction/factor. Email admission is reserved
before those locks, matching signup's global-mail -> user ordering. No mail/network
call occurs while locks are held. No administrator or SQL reset path is exposed.
"""

import base64
import hashlib
import hmac
import io
import re
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pyotp
import qrcode
import qrcode.image.svg
from sqlalchemy import delete, func, select

from app.core.exceptions import AuthenticationError
from app.models.owned_auth import (
    AuthChallenge,
    AuthSecurityEvent,
    AuthSession,
    AuthTransaction,
    MfaRecoveryCode,
    UserMfa,
)
from app.models.user import User
from app.services.owned_email_auth import EmailAuth, RestrictedGrant
from app.services.owned_passwords import check_password
from app.services.owned_sessions import (
    authenticate_recent_session,
    authenticate_session,
    complete_sign_in,
    digest,
    new_credential,
    revoke_all_sessions,
)

RECOVERY_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"  # 31 symbols, 28 chars >138 bits.


@dataclass(frozen=True)
class Enrollment:
    transaction: RestrictedGrant = field(repr=False)
    secret: str | None = field(default=None, repr=False)
    qr: str | None = field(default=None, repr=False)
    mail_id: object = None


@dataclass(frozen=True)
class FactorConfirmed:
    session: object = field(repr=False)
    recovery_codes: tuple[str, ...] | None = field(default=None, repr=False)


def digits(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9 -]{6,16}", value):
        return None
    value = value.replace(" ", "").replace("-", "")
    return value if len(value) == 6 else None


def recovery_input(value):
    if not isinstance(value, str) or len(value) > 80 or not value.isascii():
        return None
    value = value.replace("-", "").replace(" ", "").upper()
    return (
        value
        if len(value) == 28 and all(c in RECOVERY_ALPHABET for c in value)
        else None
    )


class MfaService:
    def __init__(self, keys, *, client_ip="shared-mfa-preview"):
        self.keys, self.email = keys, EmailAuth(keys)
        self.client_ip = client_ip

    async def _factor(self, db, user, now):
        mfa = await db.get(UserMfa, user.id, populate_existing=True)
        if mfa is None:
            mfa = UserMfa(user_id=user.id, revision=0, failed_attempts=0)
            db.add(mfa)
            await db.flush()
        if mfa.locked_until is not None and mfa.locked_until <= now:
            mfa.failed_attempts, mfa.locked_until = 0, None
        return mfa

    def _locked(self, mfa, now):
        return mfa.locked_until is not None and mfa.locked_until > now

    async def _failure(self, db, user, mfa, tx, now):
        mfa.failed_attempts += 1
        tx.failed_attempts += 1
        if mfa.failed_attempts >= 5:
            mfa.locked_until = now + timedelta(minutes=15)
            db.add(
                AuthSecurityEvent(
                    user_id=user.id,
                    event_type="mfa_locked",
                    succeeded=False,
                    created_at=now,
                )
            )

    async def _sensitive(self, db, credential, password, now):
        try:
            user = await authenticate_recent_session(db, credential, now=now)
        except AuthenticationError:
            return None
        if not await self.email._admit(
            db,
            [("user:" + str(user.id), 5)],
            action="mfa_sensitive_admission",
            now=now,
            window=timedelta(minutes=15),
        ):
            return None
        if (
            user.hashed_password
            and not (await check_password(password, user.hashed_password))[0]
        ):
            return None
        return user

    async def _mail_budget(self, db, email, now):
        return await self.email._admit(
            db,
            [("global", 100), ("email:" + email, 3), ("ip:" + self.client_ip, 10)],
            action="email_admission",
            now=now,
        )

    async def status(self, db, credential, *, now=None):
        now = now or datetime.now(UTC)
        try:
            user = await authenticate_session(db, credential, now=now)
        except AuthenticationError:
            return None
        mfa = await db.get(UserMfa, user.id, populate_existing=True)
        count = await db.scalar(
            select(func.count())
            .select_from(MfaRecoveryCode)
            .where(
                MfaRecoveryCode.user_id == user.id, MfaRecoveryCode.used_at.is_(None)
            )
        )
        name, domain = user.email.split("@", 1)
        return {
            "totp_enabled": bool(mfa and mfa.totp_enabled),
            "email_enabled": bool(mfa and mfa.email_enabled),
            "recovery_remaining": count,
            "masked_email": name[:1] + "***@" + domain,
        }

    async def _enrollment(self, db, user, credential, mode, now, **context):
        session = await db.scalar(
            select(AuthSession).where(
                AuthSession.token_digest == digest(credential, prefix="fs")
            )
        )
        mfa = await self._factor(db, user, now)
        token = new_credential("ft")
        tx = AuthTransaction(
            id=uuid4(),
            user_id=user.id,
            purpose="mfa_enrollment",
            token_digest=digest(token, prefix="ft"),
            security_version=user.security_version,
            mfa_revision=mfa.revision,
            primary_method=session.primary_method,
            primary_verified_at=session.primary_verified_at,
            created_at=now,
            expires_at=now + timedelta(minutes=5),
        )
        tx.context_ciphertext, tx.context_key_id = self.keys.seal(
            {
                "mode": mode,
                "session_digest": digest(credential, prefix="fs"),
                **context,
            },
            purpose="mfa-enrollment",
            row_id=tx.id,
        )
        db.add(tx)
        await db.flush()
        return tx, RestrictedGrant(token, tx.expires_at)

    async def begin_totp(self, db, credential, *, password=None, now=None):
        now = now or datetime.now(UTC)
        user = await self._sensitive(db, credential, password, now)
        if user is None:
            return None
        mfa = await self._factor(db, user, now)
        if mfa.totp_enabled or self._locked(mfa, now):
            return None
        secret = pyotp.random_base32()
        mfa.pending_ciphertext, mfa.pending_key_id = self.keys.seal(
            {"secret": secret}, purpose="mfa-pending", row_id=user.id
        )
        mfa.pending_expires_at = now + timedelta(minutes=5)
        tx, grant = await self._enrollment(
            db,
            user,
            credential,
            "totp",
            now,
            pending_digest=hashlib.sha256(mfa.pending_ciphertext).hexdigest(),
        )
        mfa.pending_expires_at = tx.expires_at
        uri = pyotp.TOTP(secret).provisioning_uri(name=user.email, issuer_name="Folio")
        image = qrcode.make(uri, image_factory=qrcode.image.svg.SvgPathImage)
        output = io.BytesIO()
        image.save(output)
        return Enrollment(
            grant,
            secret,
            "data:image/svg+xml;base64," + base64.b64encode(output.getvalue()).decode(),
        )

    async def begin_email(self, db, credential, *, password=None, now=None):
        now = now or datetime.now(UTC)
        try:
            peek = await authenticate_session(db, credential, now=now, touch=False)
        except AuthenticationError:
            return None
        if not await self._mail_budget(db, peek.email, now):
            return None
        user = await self._sensitive(db, credential, password, now)
        if user is None:
            return None
        mfa = await self._factor(db, user, now)
        session = await db.scalar(
            select(AuthSession).where(
                AuthSession.token_digest == digest(credential, prefix="fs")
            )
        )
        if (
            mfa.email_enabled
            or self._locked(mfa, now)
            or (session.primary_method == "email_code" and not mfa.totp_enabled)
        ):
            return None
        tx, grant = await self._enrollment(db, user, credential, "email", now)
        mail = await self.email._queue_code(db, tx, "mfa_email_enroll", user.email, now)
        return Enrollment(grant, mail_id=mail.id)

    async def _setup(self, db, credential, enrollment, mode, now):
        # Compare owners without taking locks first, preventing cross-account
        # lock inversion if two users submit each other's enrollment credential.
        try:
            peek = await authenticate_session(db, credential, now=now, touch=False)
            owner_id = await db.scalar(
                select(AuthTransaction.user_id).where(
                    AuthTransaction.token_digest == digest(enrollment, prefix="ft")
                )
            )
            if owner_id != peek.id:
                return None, None, None
            user = await authenticate_recent_session(db, credential, now=now)
        except AuthenticationError:
            return None, None, None
        tx, owner = await self.email._load(db, enrollment, now)
        if (
            tx is None
            or owner is None
            or owner.id != user.id
            or tx.purpose != "mfa_enrollment"
        ):
            return None, None, None
        mfa = await self._factor(db, user, now)
        if tx.mfa_revision != mfa.revision or self._locked(mfa, now):
            return None, None, None
        context = self.keys.open(
            tx.context_ciphertext,
            tx.context_key_id,
            purpose="mfa-enrollment",
            row_id=tx.id,
        )
        if context.get("mode") != mode or context.get("session_digest") != digest(
            credential, prefix="fs"
        ):
            return None, None, None
        if mode == "totp" and (
            mfa.totp_enabled
            or not mfa.pending_ciphertext
            or mfa.pending_expires_at <= now
            or context.get("pending_digest")
            != hashlib.sha256(mfa.pending_ciphertext).hexdigest()
        ):
            return None, None, None
        if mode == "email" and mfa.email_enabled:
            return None, None, None
        return user, tx, mfa

    def _totp_step(self, secret, code, now, last_step):
        normalized = digits(code)
        if normalized is None:
            return None
        try:
            step = pyotp.TOTP(secret).verify_and_get_timecode(
                normalized, for_time=now, valid_window=1
            )
            return step if last_step is None or step > last_step else None
        except pyotp.OTPVerificationError:
            return None

    async def _email_code(self, db, tx, purpose, code, now):
        challenge = await db.scalar(
            select(AuthChallenge)
            .where(
                AuthChallenge.transaction_id == tx.id, AuthChallenge.purpose == purpose
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            challenge is None
            or challenge.consumed_at is not None
            or challenge.expires_at <= now
            or challenge.failed_attempts >= 5
        ):
            return False
        normalized = digits(code)
        candidate = self.keys.code_digest(
            normalized or "invalid",
            purpose=purpose,
            row_id=challenge.id,
            key_id=challenge.hash_key_id,
        )
        if normalized is None or not hmac.compare_digest(
            candidate, challenge.code_digest
        ):
            challenge.failed_attempts += 1
            return False
        challenge.consumed_at = now
        return True

    async def _codes(self, db, user, now):
        await db.execute(
            delete(MfaRecoveryCode).where(MfaRecoveryCode.user_id == user.id)
        )
        codes = []
        set_id = uuid4()
        for _ in range(10):
            raw = "".join(secrets.choice(RECOVERY_ALPHABET) for _ in range(28))
            row_id = uuid4()
            fingerprint = self.keys.code_digest(
                raw,
                purpose=f"recovery:{user.id}:{set_id}",
                row_id=row_id,
                key_id=self.keys.active_id,
            )
            db.add(
                MfaRecoveryCode(
                    id=row_id,
                    user_id=user.id,
                    set_id=set_id,
                    code_digest=fingerprint,
                    hash_key_id=self.keys.active_id,
                    created_at=now,
                )
            )
            codes.append("-".join(raw[i : i + 4] for i in range(0, 28, 4)))
        return tuple(codes)

    async def confirm(self, db, credential, enrollment, code, *, method, now=None):
        now = now or datetime.now(UTC)
        if method not in {"totp", "email"}:
            return None
        user, tx, mfa = await self._setup(db, credential, enrollment, method, now)
        if user is None:
            return None
        step = None
        if method == "totp":
            secret = self.keys.open(
                mfa.pending_ciphertext,
                mfa.pending_key_id,
                purpose="mfa-pending",
                row_id=user.id,
            )["secret"]
            step = self._totp_step(secret, code, now, None)
            valid = step is not None
        else:
            valid = await self._email_code(db, tx, "mfa_email_enroll", code, now)
        if not valid:
            await self._failure(db, user, mfa, tx, now)
            return None
        first = not (mfa.totp_enabled or mfa.email_enabled)
        if method == "totp":
            mfa.totp_ciphertext, mfa.totp_key_id = self.keys.seal(
                {"secret": secret}, purpose="mfa-active", row_id=user.id
            )
            mfa.totp_enabled, mfa.last_used_step = True, step
            mfa.pending_ciphertext = mfa.pending_key_id = mfa.pending_expires_at = None
        else:
            mfa.email_enabled = True
        mfa.revision += 1
        mfa.failed_attempts, mfa.locked_until = 0, None
        mfa.enrolled_at = mfa.enrolled_at or now
        codes = await self._codes(db, user, now) if first else None
        old_session = await db.scalar(
            select(AuthSession).where(
                AuthSession.token_digest == digest(credential, prefix="fs")
            )
        )
        await revoke_all_sessions(db, user.id)
        tx.consumed_at, tx.context_ciphertext, tx.context_key_id = now, None, None
        await self.email._security_notice(
            db, user, "Your Folio two-step verification methods changed.", now
        )
        db.add(
            AuthSecurityEvent(
                user_id=user.id,
                event_type="mfa_enabled",
                succeeded=True,
                created_at=now,
            )
        )
        token = new_credential("ft")
        new_tx = AuthTransaction(
            user_id=user.id,
            purpose="sign_in",
            token_digest=digest(token, prefix="ft"),
            security_version=user.security_version,
            mfa_revision=mfa.revision,
            primary_method=old_session.primary_method,
            primary_verified_at=old_session.primary_verified_at,
            created_at=old_session.primary_verified_at,
            expires_at=now + timedelta(minutes=5),
            mfa_method=method,
            mfa_verified_at=now,
        )
        if old_session.primary_method == "email_code" and method == "email":
            new_tx.mfa_method, new_tx.mfa_verified_at = (
                old_session.mfa_method,
                old_session.mfa_verified_at,
            )
        db.add(new_tx)
        await db.flush()
        return FactorConfirmed(await complete_sign_in(db, token, now=now), codes)

    async def challenge(self, db, credential, *, now=None):
        now = now or datetime.now(UTC)
        tx, user = await self.email._load(db, credential, now)
        if (
            tx is None
            or tx.purpose != "sign_in"
            or tx.primary_verified_at is None
            or tx.mfa_method is not None
        ):
            return None
        mfa = await self._factor(db, user, now)
        if tx.mfa_revision != mfa.revision or self._locked(mfa, now):
            return None
        methods = []
        if mfa.totp_enabled:
            methods.append("totp")
        if mfa.email_enabled and tx.primary_method != "email_code":
            methods.append("email")
        remaining = await db.scalar(
            select(func.count())
            .select_from(MfaRecoveryCode)
            .where(
                MfaRecoveryCode.user_id == user.id, MfaRecoveryCode.used_at.is_(None)
            )
        )
        if (mfa.totp_enabled or mfa.email_enabled) and remaining:
            methods.append("recovery")
        if not methods:
            return None
        mail_challenge = await db.scalar(
            select(AuthChallenge).where(
                AuthChallenge.transaction_id == tx.id,
                AuthChallenge.purpose == "mfa_email",
            )
        )
        name, domain = user.email.split("@", 1)
        return {
            "resend_at": mail_challenge.next_send_at.isoformat()
            if mail_challenge
            else None,
            "methods": methods,
            "preferred": methods[0],
            "masked_email": name[:1] + "***@" + domain,
            "expires_at": tx.expires_at.isoformat(),
        }

    async def send_email(self, db, credential, *, now=None):
        now = now or datetime.now(UTC)
        try:
            fingerprint = digest(credential, prefix="ft")
        except AuthenticationError:
            return None
        email = await db.scalar(
            select(User.email)
            .join(AuthTransaction, AuthTransaction.user_id == User.id)
            .where(AuthTransaction.token_digest == fingerprint)
        )
        if email is None:
            return None
        # Read-only cooldown precheck before reserving the shared mail budget.
        # Recheck under the user/transaction lock below for concurrent requests.
        cooldown = await db.scalar(
            select(AuthChallenge.next_send_at)
            .join(AuthTransaction, AuthTransaction.id == AuthChallenge.transaction_id)
            .where(
                AuthTransaction.token_digest == fingerprint,
                AuthChallenge.purpose == "mfa_email",
            )
        )
        if cooldown is not None and cooldown > now:
            return None
        if not await self._mail_budget(db, email, now):
            return None
        tx, user = await self.email._load(db, credential, now)
        if (
            tx is None
            or tx.purpose != "sign_in"
            or tx.primary_verified_at is None
            or tx.mfa_method is not None
        ):
            return None
        mfa = await self._factor(db, user, now)
        if (
            not mfa.email_enabled
            or tx.primary_method == "email_code"
            or tx.mfa_revision != mfa.revision
            or self._locked(mfa, now)
        ):
            return None
        challenge = await db.scalar(
            select(AuthChallenge)
            .where(
                AuthChallenge.transaction_id == tx.id,
                AuthChallenge.purpose == "mfa_email",
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if challenge is not None and (
            challenge.consumed_at is not None or challenge.next_send_at > now
        ):
            return None
        mail = await self.email._queue_code(
            db, tx, "mfa_email", user.email, now, challenge
        )
        return mail.id

    async def verify(self, db, credential, code, *, method, now=None):
        now = now or datetime.now(UTC)
        tx, user = await self.email._load(db, credential, now)
        if (
            tx is None
            or tx.purpose != "sign_in"
            or tx.primary_verified_at is None
            or tx.mfa_method is not None
            or method not in {"totp", "email", "recovery"}
        ):
            return None
        mfa = await self._factor(db, user, now)
        if (
            not (mfa.totp_enabled or mfa.email_enabled)
            or tx.mfa_revision != mfa.revision
            or self._locked(mfa, now)
        ):
            return None
        valid = False
        if method == "totp" and mfa.totp_enabled:
            secret = self.keys.open(
                mfa.totp_ciphertext,
                mfa.totp_key_id,
                purpose="mfa-active",
                row_id=user.id,
            )["secret"]
            step = self._totp_step(secret, code, now, mfa.last_used_step)
            if step is not None:
                mfa.last_used_step, valid = step, True
        elif (
            method == "email"
            and mfa.email_enabled
            and tx.primary_method != "email_code"
        ):
            valid = await self._email_code(db, tx, "mfa_email", code, now)
        elif method == "recovery":
            normalized = recovery_input(code)
            rows = (
                await db.scalars(
                    select(MfaRecoveryCode).where(
                        MfaRecoveryCode.user_id == user.id,
                        MfaRecoveryCode.used_at.is_(None),
                    )
                )
            ).all()
            matched = None
            for row in rows:
                candidate = self.keys.code_digest(
                    normalized or "invalid",
                    purpose=f"recovery:{user.id}:{row.set_id}",
                    row_id=row.id,
                    key_id=row.hash_key_id,
                )
                if hmac.compare_digest(candidate, row.code_digest) and normalized:
                    matched = row
            if matched is not None:
                matched.used_at, valid = now, True
                db.add(
                    AuthSecurityEvent(
                        user_id=user.id,
                        event_type="mfa_recovery_used",
                        succeeded=True,
                        created_at=now,
                    )
                )
                await revoke_all_sessions(db, user.id)
                tx.security_version = user.security_version
                await self.email._security_notice(
                    db, user, "A Folio recovery code was used to sign in.", now
                )
        if not valid:
            await self._failure(db, user, mfa, tx, now)
            return None
        mfa.failed_attempts, mfa.locked_until = 0, None
        tx.mfa_method, tx.mfa_verified_at = method, now
        db.add(
            AuthSecurityEvent(
                user_id=user.id,
                event_type="mfa_verified",
                succeeded=True,
                created_at=now,
            )
        )
        await db.flush()
        return await complete_sign_in(db, credential, now=now)

    async def disable(self, db, credential, *, method, password=None, now=None):
        now = now or datetime.now(UTC)
        user = await self._sensitive(db, credential, password, now)
        if user is None or method not in {"totp", "email"}:
            return False
        mfa = await self._factor(db, user, now)
        if method == "totp":
            if not mfa.totp_enabled:
                return False
            mfa.totp_enabled = False
            mfa.totp_ciphertext = mfa.totp_key_id = mfa.last_used_step = None
            mfa.pending_ciphertext = mfa.pending_key_id = mfa.pending_expires_at = None
        else:
            if not mfa.email_enabled:
                return False
            mfa.email_enabled = False
        mfa.revision += 1
        if not (mfa.totp_enabled or mfa.email_enabled):
            await db.execute(
                delete(MfaRecoveryCode).where(MfaRecoveryCode.user_id == user.id)
            )
        await revoke_all_sessions(db, user.id)
        await self.email._security_notice(
            db, user, "A Folio two-step verification method was removed.", now
        )
        db.add(
            AuthSecurityEvent(
                user_id=user.id,
                event_type="mfa_disabled",
                succeeded=True,
                created_at=now,
            )
        )
        return True

    async def regenerate(self, db, credential, *, password=None, now=None):
        now = now or datetime.now(UTC)
        user = await self._sensitive(db, credential, password, now)
        if user is None:
            return None
        mfa = await self._factor(db, user, now)
        if not (mfa.totp_enabled or mfa.email_enabled):
            return None
        codes = await self._codes(db, user, now)
        await revoke_all_sessions(db, user.id)
        await self.email._security_notice(
            db, user, "Your Folio recovery codes were replaced.", now
        )
        db.add(
            AuthSecurityEvent(
                user_id=user.id,
                event_type="mfa_recovery_replaced",
                succeeded=True,
                created_at=now,
            )
        )
        return codes

    async def resend_setup(self, db, credential, enrollment, *, now=None):
        now = now or datetime.now(UTC)
        try:
            peek = await authenticate_session(db, credential, now=now, touch=False)
            fingerprint = digest(enrollment, prefix="ft")
        except AuthenticationError:
            return None
        cooldown = await db.scalar(
            select(AuthChallenge.next_send_at)
            .join(AuthTransaction, AuthTransaction.id == AuthChallenge.transaction_id)
            .where(
                AuthTransaction.token_digest == fingerprint,
                AuthTransaction.user_id == peek.id,
                AuthChallenge.purpose == "mfa_email_enroll",
            )
        )
        if cooldown is None or cooldown > now:
            return None
        if not await self._mail_budget(db, peek.email, now):
            return None
        user, tx, mfa = await self._setup(db, credential, enrollment, "email", now)
        if user is None:
            return None
        challenge = await db.scalar(
            select(AuthChallenge)
            .where(
                AuthChallenge.transaction_id == tx.id,
                AuthChallenge.purpose == "mfa_email_enroll",
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            challenge is None
            or challenge.consumed_at is not None
            or challenge.next_send_at > now
        ):
            return None
        mail = await self.email._queue_code(
            db, tx, "mfa_email_enroll", user.email, now, challenge
        )
        return mail.id

    async def expire_pending(self, db, *, now=None, limit=100):
        now = now or datetime.now(UTC)
        ids = (
            await db.scalars(
                select(UserMfa.user_id)
                .where(UserMfa.pending_expires_at <= now)
                .limit(limit)
            )
        ).all()
        cleared = 0
        for owner_id in ids:
            user = await db.scalar(
                select(User)
                .where(User.id == owner_id)
                .with_for_update(skip_locked=True)
            )
            if user is None:
                continue
            factor = await db.get(UserMfa, owner_id, populate_existing=True)
            if (
                factor
                and factor.pending_expires_at
                and factor.pending_expires_at <= now
            ):
                factor.pending_ciphertext = factor.pending_key_id = (
                    factor.pending_expires_at
                ) = None
                cleared += 1
        return cleared
