import hmac

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.exceptions import AuthenticationError
from app.core.security import decode_token, password_version
from app.models.user import User
from app.services.clerk_auth import get_clerk_user

security = HTTPBearer()


def require_legacy_auth() -> None:
    if settings.AUTH_PROVIDER != "legacy":
        raise HTTPException(status_code=404, detail="Not found")


async def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: AsyncSession = Depends(get_db),
) -> User:
    if settings.AUTH_PROVIDER == "owned":
        from app.api.routers.owned_preview import boundary
        from app.services.owned_sessions import (
            authenticate_session,
            check_browser_mutation,
        )

        if await boundary(request) is not None:
            raise AuthenticationError("Sign in required")
        token = credentials.credentials
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            check_browser_mutation(
                token,
                origin=request.headers.get("origin", ""),
                trusted_origin=settings.FRONTEND_URL.rstrip("/"),
                proof=request.headers.get("x-folio-csrf", ""),
            )
        return await authenticate_session(db, token)
    if settings.AUTH_PROVIDER == "clerk":
        return await get_clerk_user(request, db)

    token = credentials.credentials
    payload = decode_token(token, expected_type="access")

    user_id = payload.get("sub")
    if not user_id:
        raise AuthenticationError("Invalid token payload")

    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()

    if not user or not user.hashed_password:
        raise AuthenticationError("User no longer exists")

    if not user.is_active:
        raise AuthenticationError("Account is disabled")

    if not hmac.compare_digest(
        str(payload.get("pv", "")), password_version(user.hashed_password)
    ):
        raise AuthenticationError("Please sign in again")

    return user


async def get_current_active_user(
    current_user: User = Depends(get_current_user),
) -> User:
    return current_user


async def require_admin(
    current_user: User = Depends(get_current_user),
) -> User:
    if current_user.role != "admin":
        from app.core.exceptions import InsufficientPermissionsError

        raise InsufficientPermissionsError()
    return current_user
