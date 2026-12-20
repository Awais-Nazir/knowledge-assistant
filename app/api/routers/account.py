import json
import re
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from svix.webhooks import Webhook, WebhookVerificationError

from app.api.deps import get_current_active_user
from app.core.config import settings
from app.core.database import get_db
from app.core.exceptions import AppException
from app.models.user import User
from app.services.account_deletion import request_account_deletion

router = APIRouter()
MAX_WEBHOOK_BYTES = 64 * 1024


class DeletionConfirmation(BaseModel):
    confirmation: Literal["DELETE"]


@router.post("/account/deletion", status_code=202)
async def delete_account(
    data: DeletionConfirmation,
    db: Annotated[AsyncSession, Depends(get_db)],
    owner: Annotated[User, Depends(get_current_active_user)],
):
    if settings.AUTH_PROVIDER != "clerk" or not owner.clerk_user_id:
        raise AppException("Account deletion is unavailable.", 404)
    await request_account_deletion(db, owner.clerk_user_id)
    return {"status": "pending"}


@router.post("/webhooks/clerk", status_code=204)
async def clerk_webhook(request: Request, db: Annotated[AsyncSession, Depends(get_db)]):
    secret = settings.CLERK_WEBHOOK_SIGNING_SECRET.get_secret_value()
    if settings.AUTH_PROVIDER != "clerk" or not secret:
        raise AppException("Webhook is unavailable.", 404)

    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_WEBHOOK_BYTES:
            raise AppException("Webhook is too large.", 413)
        body.extend(chunk)
    try:
        Webhook(secret).verify(bytes(body), dict(request.headers))
        event = json.loads(body)
    except (WebhookVerificationError, ValueError):
        raise AppException("Invalid webhook signature or payload.", 400) from None

    if not isinstance(event, dict):
        raise AppException("Invalid webhook payload.", 400)
    if event.get("type") == "user.deleted":
        data = event.get("data")
        subject = data.get("id") if isinstance(data, dict) else None
        if not isinstance(subject, str) or not re.fullmatch(
            r"user_[A-Za-z0-9_-]{1,250}", subject
        ):
            raise AppException("Invalid webhook user.", 400)
        await request_account_deletion(db, subject, clerk_deleted=True)
    return Response(status_code=204)
