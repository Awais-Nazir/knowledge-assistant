"""Private BFF account facade. Browser credentials never enter browser JSON."""

import hmac
import json
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select

from app.api.routers import owned_preview as preview
from app.api.routers.owned_mfa_preview import begin_challenge, session_body
from app.core.config import settings
from app.core.exceptions import AuthenticationError
from app.models.owned_auth import AuthIdentity
from app.schemas.user import UserResponse
from app.services.owned_account import OwnedAccount
from app.services.owned_email_auth import EmailAuth
from app.services.owned_sessions import (
    authenticate_session,
    complete_sign_in,
    csrf_proof,
    revoke_all_sessions,
    revoke_session,
)

router = APIRouter(prefix="/owned-preview", include_in_schema=False)


class AccountInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    client_bucket: str = Field(default="shared-unattributed", max_length=64, repr=False)
    action: Literal[
        "session",
        "signup_start",
        "email_start",
        "reset_start",
        "verify",
        "resend",
        "signup_finish",
        "password_login",
        "password_reset",
        "password_change",
        "email_change_start",
        "email_change_confirm",
        "logout",
        "logout_all",
        "delete",
        "google_unlink",
    ]
    credential: str = Field(default="", max_length=128, repr=False)
    transaction: str = Field(default="", max_length=128, repr=False)
    proof: str = Field(default="", max_length=128, repr=False)
    purpose: Literal["signup", "email_login", "password_reset"] = "signup"
    email: str = Field(default="", max_length=320)
    full_name: str = Field(default="", max_length=255)
    password: str | None = Field(default=None, max_length=128, repr=False)
    current_password: str | None = Field(default=None, max_length=128, repr=False)
    defer_password: bool = False
    code: str = Field(default="", max_length=80, repr=False)
    subject: str = Field(default="", max_length=255)


async def drain_requested_mail():
    # Delivery runs after the HTTP response; the worker repairs process exits.
    if not (settings.AUTH_PROVIDER == "owned" and settings.OWNED_AUTH_SEND_EMAIL):
        return
    from app.services.owned_auth_mail import dispatch_one

    auth = preview.flow()
    for _ in range(5):
        if not await dispatch_one(auth.sessions, auth.keys):
            break


async def signed_in(auth, grant, client_ip="shared-unattributed"):
    if grant is None:
        return {"ok": False, "error": "verification_failed"}
    async with auth.sessions.begin() as db:
        try:
            session = await complete_sign_in(db, grant.credential)
        except AuthenticationError:
            session = None
    if session is not None:
        return {"ok": True, "status": "signed_in", **session_body(session)}
    challenge = await begin_challenge(auth, grant.credential, client_ip=client_ip)
    if challenge is None:
        return {"ok": False, "error": "verification_failed"}
    return {
        "ok": True,
        "status": "mfa_required",
        **session_body(grant),
        "challenge": challenge,
    }


@router.post("/account")
async def account_boundary(
    request: Request, tasks: BackgroundTasks, rejected=Depends(preview.boundary)
):
    if rejected is not None or settings.AUTH_PROVIDER != "owned":
        return preview.reply({"message": "Not found"}, 404)
    try:
        if request.headers.get("content-type", "").split(";")[0] != "application/json":
            return preview.reply({"ok": False, "error": "invalid_request"}, 400)
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 8192:
                return preview.reply({"ok": False, "error": "invalid_request"}, 413)
        data = AccountInput.model_validate(json.loads(raw))
    except (ValueError, ValidationError):
        return preview.reply({"ok": False, "error": "invalid_request"}, 400)
    private = data.action in {
        "password_change",
        "email_change_start",
        "email_change_confirm",
        "logout",
        "logout_all",
        "delete",
        "google_unlink",
    }
    try:
        auth = preview.flow()
        email = EmailAuth(auth.keys)
        account = OwnedAccount(auth.keys, client_ip=data.client_bucket)
        if private and (
            not data.proof.isascii()
            or not hmac.compare_digest(data.proof, csrf_proof(data.credential))
        ):
            return preview.reply({"ok": False, "error": "invalid_request"}, 403)
        if data.action == "google_unlink":
            ok = await auth.unlink(
                data.credential,
                subject=data.subject,
                current_password=data.current_password,
            )
            tasks.add_task(drain_requested_mail)
            return preview.reply(
                {"ok": ok, "status": "signed_out" if ok else "verification_failed"}
            )
        grant = None
        async with auth.sessions.begin() as db:
            if data.action == "session":
                try:
                    user = await authenticate_session(db, data.credential, touch=False)
                except AuthenticationError:
                    return preview.reply({"ok": True, "user": None})
                if not user.time_zone_detected:
                    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

                    detected = request.headers.get("x-folio-time-zone", "")
                    if detected and len(detected) <= 64:
                        try:
                            zone = ZoneInfo(detected).key
                        except (ZoneInfoNotFoundError, ValueError):
                            pass
                        else:
                            user.time_zone, user.time_zone_detected = zone, True
                identities = (
                    await db.scalars(
                        select(AuthIdentity).where(AuthIdentity.user_id == user.id)
                    )
                ).all()
                return preview.reply(
                    {
                        "ok": True,
                        "user": UserResponse.model_validate(user).model_dump(
                            mode="json"
                        ),
                        "password_set": bool(user.hashed_password),
                        "google": [{"subject": i.subject} for i in identities],
                    }
                )
            if data.action in {"signup_start", "email_start", "reset_start"}:
                purpose = {
                    "signup_start": "signup",
                    "email_start": "email_login",
                    "reset_start": "password_reset",
                }[data.action]
                started = await email.start_email(
                    db,
                    data.email,
                    purpose=purpose,
                    full_name=data.full_name,
                    client_ip=data.client_bucket,
                )
                result = {"ok": True, "status": "code_sent", **session_body(started)}
            elif data.action == "resend":
                await email.resend(
                    db,
                    data.transaction,
                    purpose=data.purpose,
                    client_ip=data.client_bucket,
                )
                result = {"ok": True, "status": "code_sent"}
            elif data.action == "verify":
                ok = await email.verify_code(
                    db, data.transaction, data.code, purpose=data.purpose
                )
                result = {"ok": ok, "status": "verified"}
                if ok and data.purpose == "email_login":
                    from datetime import UTC, datetime, timedelta

                    from app.services.owned_email_auth import RestrictedGrant

                    grant = RestrictedGrant(
                        data.transaction, datetime.now(UTC) + timedelta(minutes=5)
                    )
            elif data.action == "signup_finish":
                grant = await email.finish_signup(
                    db,
                    data.transaction,
                    password=data.password,
                    defer_password=data.defer_password,
                )
                result = {"ok": grant is not None}
            elif data.action == "password_login":
                grant = await email.password_login(
                    db, data.email, data.password or "", client_ip=data.client_bucket
                )
                result = {"ok": grant is not None}
            elif data.action == "password_reset":
                result = {
                    "ok": await email.reset_password(
                        db, data.transaction, password=data.password or ""
                    ),
                    "status": "signed_out",
                }
            elif data.action == "password_change":
                result = {
                    "ok": await email.change_password(
                        db,
                        data.credential,
                        current_password=data.current_password,
                        password=data.password or "",
                    ),
                    "status": "signed_out",
                }
            elif data.action == "email_change_start":
                started = await account.start_email_change(
                    db, data.credential, data.email, data.current_password
                )
                result = {"ok": started is not None, "status": "code_sent"}
                if started:
                    result.update(session_body(started))
            elif data.action == "email_change_confirm":
                result = {
                    "ok": await account.confirm_email_change(
                        db, data.credential, data.transaction, data.code
                    ),
                    "status": "signed_out",
                }
            elif data.action == "delete":
                result = {
                    "ok": await account.delete_account(
                        db, data.credential, data.current_password
                    ),
                    "status": "signed_out",
                }
            else:
                owner = await authenticate_session(db, data.credential, touch=False)
                if data.action == "logout_all":
                    await revoke_all_sessions(db, owner.id)
                else:
                    await revoke_session(db, data.credential)
                result = {"ok": True, "status": "signed_out"}
        # Commit rejection counters before responding; finish grants separately.
        if grant is not None:
            result = await signed_in(auth, grant, data.client_bucket)
        if not result["ok"]:
            result["error"] = "verification_failed"
        tasks.add_task(drain_requested_mail)
        return preview.reply(result)
    except (ValueError, AuthenticationError):
        return preview.reply({"ok": False, "error": "verification_failed"})
    except Exception:
        return preview.reply({"ok": False, "error": "temporarily_unavailable"}, 503)
