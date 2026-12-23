from __future__ import annotations

from functools import lru_cache
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import Request
from httpx import HTTPError
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import AppException, AuthenticationError
from app.models.bot import Bot
from app.models.user import User

if TYPE_CHECKING:
    from clerk_backend_api import Clerk


@lru_cache(maxsize=1)
def clerk_client() -> Clerk:
    from clerk_backend_api import Clerk

    return Clerk(bearer_auth=settings.CLERK_SECRET_KEY.get_secret_value())


async def verified_clerk_profile(subject: str):
    from clerk_backend_api.models import ClerkBaseError

    try:
        profile = await clerk_client().users.get_async(user_id=subject, timeout_ms=5000)
    except ClerkBaseError as exc:
        if exc.status_code == 404:
            raise AuthenticationError("Clerk account is unavailable") from None
        raise AppException(
            "Could not verify the Clerk account. Please try again.",
            503,
            "CLERK_UNAVAILABLE",
        ) from None
    except HTTPError:
        raise AppException(
            "Could not verify the Clerk account. Please try again.",
            503,
            "CLERK_UNAVAILABLE",
        ) from None

    if (
        profile.id != subject
        or profile.banned
        or profile.locked
        or profile.deprovisioned
    ):
        raise AuthenticationError("Clerk account is unavailable")
    primary_email = next(
        (
            email
            for email in profile.email_addresses
            if email.id == profile.primary_email_address_id
        ),
        None,
    )
    if (
        not primary_email
        or not primary_email.verification
        or primary_email.verification.status != "verified"
    ):
        raise AuthenticationError("Verify your primary email address before signing in")
    return profile, primary_email.email_address.lower()


async def get_clerk_user(request: Request, db: AsyncSession) -> User:
    from clerk_backend_api import AuthenticateRequestOptions

    client = clerk_client()
    state = await client.authenticate_request_async(
        request,
        AuthenticateRequestOptions(
            authorized_parties=settings.clerk_authorized_parties,
            accepts_token=["session_token"],
        ),
    )
    claims = state.payload or {}
    subject = claims.get("sub")
    session_id = claims.get("sid")
    if (
        not state.is_authenticated
        or claims.get("iss") != settings.CLERK_ISSUER_URL.rstrip("/")
        or claims.get("azp") not in settings.clerk_authorized_parties
        or claims.get("sts", "active") != "active"
        or not isinstance(claims.get("exp"), int)
        or not isinstance(subject, str)
        or not subject.startswith("user_")
        or len(subject) > 255
        or not isinstance(session_id, str)
        or not session_id.startswith("sess_")
    ):
        raise AuthenticationError("Invalid Clerk session")

    lookup = select(User).where(User.clerk_user_id == subject)
    user = await db.scalar(lookup)
    if user is None:
        profile, email = await verified_clerk_profile(subject)
        full_name = " ".join(filter(None, (profile.first_name, profile.last_name)))
        user = await db.scalar(
            insert(User)
            .values(
                clerk_user_id=subject,
                email=email,
                full_name=(full_name.strip() or "Folio owner")[:255],
            )
            .on_conflict_do_nothing()
            .returning(User)
        )
        if user is not None:
            from app.services.subscriptions import start_trial

            await start_trial(db, user)
            db.add(Bot(user_id=user.id))
            await db.flush()
        else:
            # Concurrent sign-ins reuse the same account by Clerk ID.
            user = await db.scalar(lookup)
            if user is None:
                raise AppException(
                    "This email belongs to an existing Folio account. "
                    "Contact support to link it.",
                    status_code=409,
                    error_code="CLERK_ACCOUNT_LINK_REQUIRED",
                )

    if not user.is_active:
        raise AuthenticationError("Account is disabled")

    if not user.time_zone_detected:
        detected = request.headers.get("x-folio-time-zone", "")
        if detected and len(detected) <= 64:
            try:
                zone = ZoneInfo(detected).key
            except (ZoneInfoNotFoundError, ValueError):
                pass
            else:
                # Competing sign-ins can initialize the zone only once.
                result = await db.execute(
                    update(User)
                    .where(User.id == user.id, User.time_zone_detected.is_(False))
                    .values(time_zone=zone, time_zone_detected=True)
                )
                if not result.rowcount:
                    await db.refresh(user)
    return user
