from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user
from app.core.database import get_db
from app.core.plans import MAX_QUESTION_LENGTH, account_plan
from app.models.user import User
from app.services.document_service import document_service
from app.services.subscriptions import billing_status
from app.services.usage_quota import daily_usage

router = APIRouter(prefix="/usage", tags=["usage"])


class Allowance(BaseModel):
    used: int
    limit: int


class UsageResponse(BaseModel):
    plan: str
    message_window: str = "daily"
    message_ends_at: datetime | None = None
    subscription_active: bool = True
    time_zone: str
    resets_at: datetime
    messages: Allowance
    uploads: Allowance
    stored_pdf_pages: Allowance
    pdf_size_mb: int
    max_question_length: int


@router.get("")
async def get_usage(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_active_user),
) -> UsageResponse:
    plan, limits = account_plan(user)
    today = await daily_usage(user.id, user.time_zone)
    billing = await billing_status(db, user)
    periodic = billing["mode"] == "period"
    return UsageResponse(
        message_window="trial"
        if periodic and billing["plan"] == "trial"
        else "period"
        if periodic
        else "daily",
        message_ends_at=billing["ends_at"],
        subscription_active=billing["active"],
        plan=plan,
        time_zone=user.time_zone,
        resets_at=today.resets_at,
        messages=Allowance(
            used=(billing["used"] or 0) + billing["prepaid_used"],
            limit=(billing["questions"] or 0) + billing["prepaid"],
        )
        if periodic
        else Allowance(used=today.messages, limit=limits.messages_per_day),
        uploads=Allowance(used=today.uploads, limit=limits.uploads_per_day),
        stored_pdf_pages=Allowance(
            used=await document_service.stored_pdf_pages(db, user),
            limit=limits.stored_pdf_pages,
        ),
        pdf_size_mb=limits.pdf_size_mb,
        max_question_length=MAX_QUESTION_LENGTH,
    )
