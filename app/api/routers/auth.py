from fastapi import APIRouter, Depends, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_legacy_auth
from app.core.database import get_db
from app.core.rate_limit import rate_limit
from app.models.user import User
from app.schemas.auth import (
    AccessTokenResponse,
    LoginRequest,
    RefreshRequest,
    RegisterRequest,
    TokenResponse,
)
from app.schemas.common import SuccessResponse
from app.schemas.user import UserResponse
from app.services.auth_service import auth_service

router = APIRouter(prefix="/auth", tags=["auth"])
legacy_router = APIRouter(
    prefix="/auth", tags=["auth"], dependencies=[Depends(require_legacy_auth)]
)


@legacy_router.post(
    "/register",
    response_model=UserResponse,
    status_code=status.HTTP_201_CREATED,
)
async def register(
    data: RegisterRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    await rate_limit(
        "register-ip", request.client.host if request.client else "unknown", 10, 3600
    )
    return await auth_service.register(db, data)


@legacy_router.post(
    "/login",
    response_model=TokenResponse,
)
async def login(
    data: LoginRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    peer = request.client.host if request.client else "unknown"
    await rate_limit("login-ip", peer, 60, 60)
    await rate_limit("login-account-ip", f"{peer}:{data.email.lower()}", 12, 300)
    return await auth_service.login(db, data)


@legacy_router.post(
    "/refresh",
    response_model=AccessTokenResponse,
)
async def refresh(
    data: RefreshRequest,
    db: AsyncSession = Depends(get_db),
):
    return await auth_service.refresh(db, data)


@legacy_router.post(
    "/logout",
    response_model=SuccessResponse,
)
async def logout(
    data: RefreshRequest,
    db: AsyncSession = Depends(get_db),
):
    await auth_service.logout(db, data.refresh_token)
    return SuccessResponse(message="Logged out successfully")


@legacy_router.post(
    "/logout-all",
    response_model=SuccessResponse,
)
async def logout_all(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await auth_service.logout_all(db, str(current_user.id))
    return SuccessResponse(message="Logged out from all devices successfully")


# @router.post(
#     "/logout",
#     status_code=status.HTTP_204_NO_CONTENT,
# )
# async def logout(
#     data: RefreshRequest,
#     db: AsyncSession = Depends(get_db),
# ):
#     await auth_service.logout(db, data.refresh_token)


# @router.post(
#     "/logout-all",
#     status_code=status.HTTP_204_NO_CONTENT,
# )
# async def logout_all(
#     db: AsyncSession = Depends(get_db),
#     current_user: User = Depends(get_current_user),
# ):
#     await auth_service.logout_all(db, str(current_user.id))


@router.get(
    "/me",
    response_model=UserResponse,
)
async def get_me(
    current_user: User = Depends(get_current_user),
):
    return UserResponse.model_validate(current_user)
