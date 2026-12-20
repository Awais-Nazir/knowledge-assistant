"""Server-to-server Google acceptance boundary; disabled by default.

This preview does not authorize existing product APIs or replace Clerk. Only the
same-origin Next BFF receives credentials; browser responses must never relay them.
"""

import hmac
import json
from functools import lru_cache
from typing import Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.exceptions import AuthenticationError
from app.services.owned_auth_crypto import AuthKeys
from app.services.owned_google_auth import GoogleAuth
from app.services.owned_google_provider import GoogleConfig, GoogleProvider
from app.services.owned_sessions import (
    authenticate_session,
    complete_sign_in,
    csrf_proof,
    revoke_session,
)

router = APIRouter(prefix="/owned-preview", include_in_schema=False)


def reply(body, status=200):
    return JSONResponse(
        body,
        status_code=status,
        headers={
            "Cache-Control": "private, no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "X-Robots-Tag": "noindex, nofollow",
        },
    )


@lru_cache
def flow():
    return GoogleAuth(
        AsyncSessionLocal,
        AuthKeys.from_settings(settings),
        GoogleProvider(GoogleConfig.from_settings(settings)),
    )


async def boundary(request: Request):
    configured = settings.OWNED_AUTH_BFF_SECRET.get_secret_value()
    supplied = request.headers.get("x-folio-auth-gateway", "")
    if (
        (not settings.OWNED_AUTH_PREVIEW_ENABLED and settings.AUTH_PROVIDER != "owned")
        or len(configured) < 43
        or not configured.isascii()
        or not supplied.isascii()
        or len(supplied) > 256
        or not hmac.compare_digest(supplied, configured)
    ):
        return reply({"message": "Not found"}, 404)
    return None


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    client_bucket: str = Field(default="shared-unattributed", max_length=64, repr=False)
    action: Literal["start", "callback", "session", "logout"]
    credential: str = Field(default="", max_length=128, repr=False)
    state: str | None = Field(default=None, max_length=128, repr=False)
    code: str | None = Field(default=None, max_length=4096, repr=False)
    error: str | None = Field(default=None, max_length=128)
    proof: str = Field(default="", max_length=128, repr=False)
    mode: Literal["sign_in", "link"] = "sign_in"
    session: str = Field(default="", max_length=128, repr=False)


@router.post("/google")
async def google_boundary(request: Request, rejected=Depends(boundary)):
    if rejected is not None:
        return rejected
    try:
        if request.headers.get("content-type", "").split(";")[0] != "application/json":
            return reply({"message": "Invalid request"}, 400)
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 8192:
                return reply({"message": "Invalid request"}, 413)
        data = Input.model_validate(json.loads(raw))
    except (ValueError, ValidationError):
        return reply({"message": "Invalid request"}, 400)
    try:
        auth = flow()
        if data.action == "start":
            # Conservative shared preview bucket; no untrusted forwarded IP parsing.
            if data.mode == "link" and (
                not data.proof.isascii()
                or not hmac.compare_digest(data.proof, csrf_proof(data.session))
            ):
                return reply({"status": "failed"}, 403)
            started = await auth.start(
                client_ip=data.client_bucket,
                mode=data.mode,
                session_credential=data.session or None,
            )
            if started is None:
                return reply({"status": "try_later"}, 429)
            return reply(
                {
                    "credential": started.browser_credential,
                    "url": started.authorization_url,
                    "expires_at": started.expires_at.isoformat(),
                }
            )
        if data.action == "callback":
            result = await auth.callback(
                data.credential,
                state=data.state,
                code=data.code,
                error=data.error,
                session_credential=data.session or None,
            )
            if result.status != "sign_in":
                return reply({"status": result.status})
            async with auth.sessions.begin() as db:
                try:
                    grant = await complete_sign_in(db, result.sign_in.credential)
                except AuthenticationError:
                    grant = None
            if grant is None:
                from app.api.routers.owned_mfa_preview import begin_challenge

                challenge = await begin_challenge(
                    auth, result.sign_in.credential, client_ip=data.client_bucket
                )
                if challenge is None:
                    return reply({"status": "failed"})
                return reply(
                    {
                        "status": "mfa_required",
                        "credential": result.sign_in.credential,
                        "expires_at": result.sign_in.expires_at.isoformat(),
                        "challenge": challenge,
                    }
                )
            return reply(
                {
                    "status": "signed_in",
                    "credential": grant.credential,
                    "expires_at": grant.expires_at.isoformat(),
                }
            )
        if data.action == "session":
            async with auth.sessions.begin() as db:
                try:
                    owner = await authenticate_session(db, data.credential, touch=False)
                except AuthenticationError:
                    return reply({"authenticated": False})
                return reply(
                    {
                        "authenticated": True,
                        "email": owner.email,
                        "name": owner.full_name,
                    }
                )
        try:
            expected = csrf_proof(data.credential)
            if not data.proof.isascii() or not hmac.compare_digest(
                data.proof, expected
            ):
                return reply({"message": "Invalid request"}, 403)
            async with auth.sessions.begin() as db:
                await revoke_session(db, data.credential)
        except AuthenticationError:
            return reply({"message": "Invalid request"}, 403)
        return reply({"status": "signed_out"})
    except Exception:
        # Do not send config values, exchange responses, validation inputs or tokens
        # to the app-wide debug exception handler. Operational health is a later gate.
        return reply({"message": "Authentication is temporarily unavailable"}, 503)
