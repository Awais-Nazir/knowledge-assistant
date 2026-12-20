"""Bounded outbox dispatcher, enabled only for explicitly configured owned auth.

Claim commits before network I/O. A timeout/crash is ambiguous: never automatically
resubmit a claimed mail. A user can request a fresh, rate-limited code. Expired and
terminal payloads are scrubbed; future worker wiring must run expire_payloads too.
"""

import asyncio
from datetime import UTC, datetime
from email.message import EmailMessage

from sqlalchemy import select

from app.models.owned_auth import AuthChallenge, AuthEmailOutbox, AuthTransaction
from app.services.email import EmailDeliveryError, send_email
from app.services.owned_auth_crypto import AuthKeys
from app.services.owned_email_auth import EmailAuth

SUBJECTS = {
    "email_change": "Confirm your new Folio email",
    "email_verify": "Verify your Folio email",
    "email_login": "Your Folio sign-in code",
    "password_reset": "Reset your Folio password",
    "security_notice": "Folio account security notice",
    "mfa_email": "Your Folio verification code",
    "mfa_email_enroll": "Confirm Folio email verification",
}


async def expire_payloads(sessions, *, now=None, limit=100):
    now = now or datetime.now(UTC)
    async with sessions.begin() as db:
        rows = (
            await db.scalars(
                select(AuthEmailOutbox)
                .where(
                    AuthEmailOutbox.expires_at <= now,
                    AuthEmailOutbox.payload_ciphertext != b"",
                )
                .order_by(AuthEmailOutbox.expires_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        ).all()
        for row in rows:
            row.payload_ciphertext = b""
            if row.status in {"pending", "sending"}:
                row.status, row.last_error_code = "cancelled", "EXPIRED"
    # Separate transaction avoids mail -> transaction lock inversion with resend.
    async with sessions.begin() as db:
        # Temporary registration email/name is retained only until transaction expiry.
        transactions = (
            await db.scalars(
                select(AuthTransaction)
                .where(
                    AuthTransaction.expires_at <= now,
                    AuthTransaction.context_ciphertext.is_not(None),
                )
                .order_by(AuthTransaction.expires_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        ).all()
        for tx in transactions:
            tx.context_ciphertext, tx.context_key_id = None, None
        return len(rows)


async def dispatch_one(
    sessions, keys: AuthKeys, *, sender=send_email, now=None, mail_id=None
) -> bool:
    now = now or datetime.now(UTC)
    async with sessions.begin() as db:
        due = await db.scalar(
            select(AuthEmailOutbox.id)
            .where(
                AuthEmailOutbox.status == "pending",
                AuthEmailOutbox.next_attempt_at <= now,
                *([AuthEmailOutbox.id == mail_id] if mail_id is not None else []),
            )
            .limit(1)
        )
        if due is None:
            return False
        # Persisted fleet-wide send ceiling includes notices, retries and worker races.
        # This bucket is separate from request admissions and locked before mail rows.
        if not await EmailAuth(keys)._admit(
            db, [("hour", 100)], action="mail_dispatch_hour", now=now
        ):
            return False
        from datetime import timedelta

        if not await EmailAuth(keys)._admit(
            db,
            [("day", 500)],
            action="mail_dispatch_day",
            now=now,
            window=timedelta(days=1),
        ):
            return False
        row = await db.scalar(
            select(AuthEmailOutbox)
            .where(
                AuthEmailOutbox.status == "pending",
                AuthEmailOutbox.next_attempt_at <= now,
                *([AuthEmailOutbox.id == mail_id] if mail_id is not None else []),
            )
            .order_by(AuthEmailOutbox.created_at, AuthEmailOutbox.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if row is None:
            return False
        tx = (
            await db.get(AuthTransaction, row.transaction_id)
            if row.transaction_id
            else None
        )
        challenge = (
            await db.get(AuthChallenge, row.challenge_id) if row.challenge_id else None
        )
        notice = row.template == "security_notice"
        if (
            row.expires_at <= now
            or row.template not in SUBJECTS
            or (
                not notice
                and (
                    tx is None
                    or tx.consumed_at is not None
                    or tx.expires_at <= now
                    or challenge is None
                    or challenge.consumed_at is not None
                    or challenge.expires_at <= now
                )
            )
        ):
            row.status, row.payload_ciphertext = "cancelled", b""
            return True
        try:
            payload = keys.open(
                row.payload_ciphertext,
                row.payload_key_id,
                purpose="mail",
                row_id=row.id,
            )
            if not notice and payload["generation"] != challenge.generation:
                row.status, row.payload_ciphertext = "cancelled", b""
                return True
            message = EmailMessage()
            message["To"] = payload["email"]
            message["Subject"] = SUBJECTS[row.template]
            if notice:
                message.set_content(
                    payload["body"] + "\n\nIf this was not you, "
                    "recover your account through Folio and contact "
                    "support@saswares.com."
                )
            else:
                minutes = (
                    5
                    if row.template in {"mfa_email", "mfa_email_enroll", "email_login"}
                    else 10
                )
                message.set_content(
                    f"Your Folio code is {payload['code']}.\n\n"
                    "Enter it only in the Folio flow you started. It expires within "
                    f"{minutes} minutes. Do not share it. If you did not request this, "
                    "ignore this email."
                )
        except Exception:
            # Missing key, damaged payload and malformed headers fail closed.
            row.status, row.last_error_code = "failed", "PAYLOAD_UNAVAILABLE"
            row.payload_ciphertext = b""
            return True
        row.status, row.attempts = "sending", row.attempts + 1
        mail_id = row.id
    error = None
    try:
        await asyncio.to_thread(sender, message, kind="auth")
    except EmailDeliveryError as exc:
        error = exc.code
    except Exception:
        error = "DELIVERY_UNCERTAIN"
    async with sessions.begin() as db:
        row = await db.scalar(
            select(AuthEmailOutbox)
            .where(AuthEmailOutbox.id == mail_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if row is not None and row.status == "sending":
            row.status, row.last_error_code = ("failed" if error else "sent"), error
            row.sent_at = None if error else now
            row.payload_ciphertext = b""
    return True
