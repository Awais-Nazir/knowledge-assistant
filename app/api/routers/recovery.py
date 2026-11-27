import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import smtplib
import ssl
import uuid
from email.message import EmailMessage

from fastapi import APIRouter, BackgroundTasks, Depends, Request
from pydantic import BaseModel, EmailStr, Field, field_validator
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_legacy_auth
from app.core.config import settings
from app.core.database import get_db
from app.core.exceptions import AppException, ValidationError
from app.core.rate_limit import rate_limit
from app.core.security import hash_password, password_version
from app.models.user import User
from app.repositories.user_repo import refresh_token_repo, user_repo

router = APIRouter(dependencies=[Depends(require_legacy_auth)])


class ForgotRequest(BaseModel):
    email: EmailStr


class ResetRequest(BaseModel):
    token: str = Field(min_length=20, max_length=200)
    password: str = Field(min_length=8, max_length=72)

    @field_validator("password")
    @classmethod
    def strong_password(cls, value):
        if (
            len(value.encode()) > 72
            or not any(c.isupper() for c in value)
            or not any(c.isdigit() for c in value)
        ):
            raise ValueError("Use 8–72 bytes, an uppercase letter, and a number.")
        return value


def send_reset_email(email: str, token: str):
    message = EmailMessage()
    message["From"] = settings.SMTP_FROM
    message["To"] = email
    message["Subject"] = "Reset your Folio password"
    # Fragment keeps the secret out of server request URLs and referrer headers.
    reset_url = f"{settings.FRONTEND_URL.rstrip('/')}/auth/reset-password#token={token}"
    message.set_content(
        f"Reset your password within 30 minutes:\n{reset_url}\n"
        "Ignore this email if you did not request it."
    )
    try:
        with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=20) as smtp:
            if settings.SMTP_STARTTLS:
                smtp.starttls(context=ssl.create_default_context())
            if settings.SMTP_USERNAME:
                smtp.login(settings.SMTP_USERNAME, settings.SMTP_PASSWORD)
            smtp.send_message(message)
    except Exception:
        logging.getLogger(__name__).error("Password recovery email delivery failed")


@router.post("/forgot-password")
async def forgot_password(
    data: ForgotRequest,
    request: Request,
    tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    if not settings.SMTP_HOST or not settings.SMTP_FROM:
        raise AppException(
            "Email recovery is not configured on this deployment. "
            "Contact the workspace administrator.",
            503,
        )
    await rate_limit(
        "reset-ip", request.client.host if request.client else "unknown", 10, 3600
    )
    await rate_limit("reset-email", data.email.lower(), 3, 3600)
    user = await user_repo.get_by_email(db, data.email)
    if user and user.is_active and user.hashed_password:
        token = secrets.token_urlsafe(32)
        key = "password-reset:" + hashlib.sha256(token.encode()).hexdigest()
        async with Redis.from_url(settings.REDIS_URL) as redis:
            await redis.set(
                key,
                json.dumps(
                    {
                        "user_id": str(user.id),
                        "version": password_version(user.hashed_password),
                    }
                ),
                ex=1800,
            )
        tasks.add_task(send_reset_email, user.email, token)
    return {
        "message": "If an eligible account exists, a reset link will arrive by email."
    }


@router.post("/reset-password")
async def reset_password(
    data: ResetRequest, request: Request, db: AsyncSession = Depends(get_db)
):
    await rate_limit(
        "reset-submit", request.client.host if request.client else "unknown", 20, 3600
    )
    key = "password-reset:" + hashlib.sha256(data.token.encode()).hexdigest()
    async with Redis.from_url(settings.REDIS_URL) as redis:
        raw = await redis.getdel(key)
    if not raw:
        raise ValidationError("Reset link is invalid, expired, or already used.")
    payload = json.loads(raw)
    result = await db.execute(
        select(User).where(User.id == uuid.UUID(payload["user_id"])).with_for_update()
    )
    user = result.scalar_one_or_none()
    if (
        not user
        or not user.is_active
        or not user.hashed_password
        or not hmac.compare_digest(
            payload["version"], password_version(user.hashed_password)
        )
    ):
        raise ValidationError("Reset link is no longer valid. Request a new link.")
    user.hashed_password = await asyncio.to_thread(hash_password, data.password)
    await refresh_token_repo.revoke_all_for_user(db, user.id)
    await db.commit()
    return {"message": "Password updated. Sign in with your new password."}
