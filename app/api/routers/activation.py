import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user, require_admin
from app.core.database import get_db
from app.core.exceptions import AppException
from app.models.user import User
from app.services.activation import (
    activation_profile,
    approve_demo_activation,
    request_demo_activation,
)

router = APIRouter(tags=["activation"])
Owner = Annotated[User, Depends(get_current_active_user)]
Admin = Annotated[User, Depends(require_admin)]
Database = Annotated[AsyncSession, Depends(get_db)]


class DemoActivationRequest(BaseModel):
    plan: Literal["starter", "pro", "business"]
    demo: Literal[True]


@router.get("/activation")
async def read_activation(owner: Owner):
    return activation_profile(owner)


@router.get("/admin/activations")
async def pending_activations(db: Database, admin: Admin):
    owners = await db.scalars(
        select(User)
        .where(User.activation_status == "pending", User.is_active.is_(True))
        .order_by(User.activation_requested_at)
        .limit(100)
    )
    return [
        {"user_id": owner.id, "email": owner.email, **activation_profile(owner)}
        for owner in owners
    ]


@router.post("/activation/demo")
async def start_demo_activation(
    data: DemoActivationRequest, db: Database, owner: Owner
):
    locked = await db.scalar(
        select(User)
        .where(User.id == owner.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked is None:
        raise AppException("Workspace not found.", 404)
    request_demo_activation(locked, data.plan)
    await db.commit()
    return activation_profile(locked)


@router.post("/admin/activations/{user_id}/approve-demo")
async def approve_activation(user_id: uuid.UUID, db: Database, admin: Admin):
    owner = await db.scalar(select(User).where(User.id == user_id).with_for_update())
    if owner is None:
        raise AppException("Workspace not found.", 404)
    approve_demo_activation(owner)
    await db.commit()
    return activation_profile(owner)
