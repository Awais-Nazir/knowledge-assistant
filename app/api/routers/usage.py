from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user
from app.core.database import get_db
from app.core.exceptions import ValidationError
from app.core.plans import MAX_QUESTION_LENGTH, account_plan
from app.models.user import User
from app.services.document_service import document_service
from app.services.usage_quota import daily_usage

router = APIRouter(prefix="/usage", tags=["usage"])


class Allowance(BaseModel):
    used: int
    limit: int


class UsageResponse(BaseModel):
    plan: str
    time_zone: str
    resets_at: datetime
    messages: Allowance
    uploads: Allowance
    stored_pdf_pages: Allowance
    pdf_size_mb: int
    max_question_length: int


class TimeZoneRequest(BaseModel):
    time_zone: str = Field(min_length=1, max_length=64)


@router.get("")
async def get_usage(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_active_user),
) -> UsageResponse:
    plan, limits = account_plan(user)
    today = await daily_usage(user.id, user.time_zone)
    return UsageResponse(
        plan=plan,
        time_zone=user.time_zone,
        resets_at=today.resets_at,
        messages=Allowance(used=today.messages, limit=limits.messages_per_day),
        uploads=Allowance(used=today.uploads, limit=limits.uploads_per_day),
        stored_pdf_pages=Allowance(
            used=await document_service.stored_pdf_pages(db, user),
            limit=limits.stored_pdf_pages,
        ),
        pdf_size_mb=limits.pdf_size_mb,
        max_question_length=MAX_QUESTION_LENGTH,
    )


@router.patch("/time-zone")
async def update_time_zone(
    data: TimeZoneRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_active_user),
) -> UsageResponse:
    try:
        ZoneInfo(data.time_zone)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValidationError("Choose a valid IANA time zone.") from None

    user.time_zone = data.time_zone
    return await get_usage(db, user)
