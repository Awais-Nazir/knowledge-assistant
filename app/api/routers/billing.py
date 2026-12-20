from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user
from app.core.database import get_db
from app.models.user import User
from app.services.subscriptions import billing_status

router = APIRouter(prefix="/billing", tags=["subscriptions"])


@router.get("")
async def get_billing(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_active_user),
):
    return await billing_status(db, user)
