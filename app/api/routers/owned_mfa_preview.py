"""Disabled-by-default same-origin BFF acceptance API for owned MFA."""

import hmac
import json
from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.api.routers import owned_preview as preview
from app.core.config import settings
from app.models.owned_auth import AuthEmailOutbox
from app.services.email import email_ready
from app.services.owned_auth_mail import dispatch_one
from app.services.owned_mfa import MfaService
from app.services.owned_sessions import csrf_proof

router = APIRouter(prefix="/owned-preview", include_in_schema=False)


class MfaInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    client_bucket: str = Field(default="shared-unattributed", max_length=64, repr=False)
    action: Literal[
        "status",
        "begin_totp",
        "begin_email",
        "confirm",
        "resend_setup",
        "challenge",
        "send_email",
        "verify",
        "disable",
        "regenerate",
    ]
    credential: str = Field(max_length=128, repr=False)
    proof: str = Field(default="", max_length=128, repr=False)
    enrollment: str = Field(default="", max_length=128, repr=False)
    password: str | None = Field(default=None, max_length=128, repr=False)
    code: str = Field(default="", max_length=80, repr=False)
    method: Literal["totp", "email", "recovery"] = "totp"


async def delivery(auth, mail_id):
    if mail_id is None:
        return "not_sent"
    if not (
        settings.OWNED_AUTH_PREVIEW_SEND_EMAIL
        or settings.AUTH_PROVIDER == "owned"
        and settings.OWNED_AUTH_SEND_EMAIL
    ):
        return "queued"
    await dispatch_one(auth.sessions, auth.keys, mail_id=mail_id)
    async with auth.sessions() as db:
        mail = await db.get(AuthEmailOutbox, mail_id)
        return "sent" if mail is not None and mail.status == "sent" else "failed"


async def begin_challenge(auth, credential, client_ip="shared-unattributed"):
    mfa = MfaService(auth.keys, client_ip=client_ip)
    async with auth.sessions.begin() as db:
        challenge = await mfa.challenge(db, credential)
    if challenge is None:
        return None
    if challenge["preferred"] == "email":
        async with auth.sessions.begin() as db:
            mail_id = await mfa.send_email(db, credential)
        challenge["delivery"] = await delivery(auth, mail_id)
    return challenge


def session_body(grant):
    return {"credential": grant.credential, "expires_at": grant.expires_at.isoformat()}


@router.post("/mfa")
async def mfa_boundary(request: Request, rejected=Depends(preview.boundary)):
    if rejected is not None:
        return rejected
    try:
        if request.headers.get("content-type", "").split(";")[0] != "application/json":
            return preview.reply({"ok": False, "error": "invalid_request"}, 400)
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 8192:
                return preview.reply({"ok": False, "error": "invalid_request"}, 413)
        data = MfaInput.model_validate(json.loads(raw))
    except (ValueError, ValidationError):
        return preview.reply({"ok": False, "error": "invalid_request"}, 400)
    try:
        auth = preview.flow()
        mfa = MfaService(auth.keys, client_ip=data.client_bucket)
        pending = data.action in {"challenge", "send_email", "verify"}
        if not pending and data.action != "status":
            expected = csrf_proof(data.credential)
            if not data.proof.isascii() or not hmac.compare_digest(
                data.proof, expected
            ):
                return preview.reply({"ok": False, "error": "invalid_request"}, 403)
        mail_id = None
        async with auth.sessions.begin() as db:
            if data.action == "status":
                state = await mfa.status(db, data.credential)
                if state is not None:
                    from app.services.owned_sessions import authenticate_session

                    user = await authenticate_session(db, data.credential)
                    state["password_required"] = bool(user.hashed_password)
                    state["email_available"] = bool(
                        (
                            settings.OWNED_AUTH_PREVIEW_SEND_EMAIL
                            or settings.AUTH_PROVIDER == "owned"
                            and settings.OWNED_AUTH_SEND_EMAIL
                        )
                        and email_ready("auth")
                    )
                result = {"ok": state is not None, "state": state}
            elif data.action in {"begin_totp", "begin_email"}:
                setup = await (
                    mfa.begin_totp(db, data.credential, password=data.password)
                    if data.action == "begin_totp"
                    else mfa.begin_email(db, data.credential, password=data.password)
                )
                result = {"ok": setup is not None}
                if setup is not None:
                    result.update(
                        {
                            "credential": setup.transaction.credential,
                            "expires_at": setup.transaction.expires_at.isoformat(),
                            "secret": setup.secret,
                            "qr": setup.qr,
                        }
                    )
                    mail_id = setup.mail_id
            elif data.action == "confirm":
                confirmed = await mfa.confirm(
                    db, data.credential, data.enrollment, data.code, method=data.method
                )
                result = {"ok": confirmed is not None}
                if confirmed is not None:
                    result.update(session_body(confirmed.session))
                    result["recovery_codes"] = confirmed.recovery_codes
            elif data.action == "challenge":
                challenge = await mfa.challenge(db, data.credential)
                result = {"ok": challenge is not None, "challenge": challenge}
            elif data.action == "resend_setup":
                mail_id = await mfa.resend_setup(db, data.credential, data.enrollment)
                result = {"ok": mail_id is not None}
            elif data.action == "send_email":
                mail_id = await mfa.send_email(db, data.credential)
                result = {"ok": mail_id is not None}
            elif data.action == "verify":
                grant = await mfa.verify(
                    db, data.credential, data.code, method=data.method
                )
                result = {"ok": grant is not None}
                if grant is not None:
                    result.update(session_body(grant))
            elif data.action == "disable":
                result = {
                    "ok": await mfa.disable(
                        db, data.credential, method=data.method, password=data.password
                    )
                }
            else:
                codes = await mfa.regenerate(
                    db, data.credential, password=data.password
                )
                result = {"ok": codes is not None, "recovery_codes": codes}
        # Commit normal rejection/counter changes before constructing responses.
        if mail_id is not None:
            result["delivery"] = await delivery(auth, mail_id)
            async with auth.sessions() as db:
                mail = await db.get(AuthEmailOutbox, mail_id)
                if mail and mail.challenge_id:
                    from app.models.owned_auth import AuthChallenge

                    challenge = await db.get(AuthChallenge, mail.challenge_id)
                    result["resend_at"] = (
                        challenge.next_send_at.isoformat() if challenge else None
                    )
        if not result["ok"]:
            result["error"] = "verification_failed"
        return preview.reply(result)
    except Exception:
        return preview.reply({"ok": False, "error": "temporarily_unavailable"}, 503)
