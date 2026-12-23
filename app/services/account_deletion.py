import uuid
from datetime import UTC, datetime

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import AppException
from app.models.document import Document
from app.models.user import User
from app.services.clerk_auth import clerk_client
from app.storage.local import get_storage


async def request_account_deletion(
    db: AsyncSession, subject: str, *, clerk_deleted: bool = False
) -> None:
    owner = await db.scalar(
        select(User)
        .where(User.clerk_user_id == subject)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if owner is not None:
        owner.is_active = False
        owner.deletion_requested_at = owner.deletion_requested_at or datetime.now(UTC)
        owner.clerk_deletion_confirmed |= clerk_deleted
    await db.commit()


async def purge_pending_account(db: AsyncSession, owner_id: uuid.UUID) -> None:
    owner = await db.scalar(
        select(User)
        .where(User.id == owner_id, User.deletion_requested_at.is_not(None))
        .with_for_update(skip_locked=True)
    )
    if owner is None:
        return

    if not owner.clerk_deletion_confirmed and owner.clerk_user_id:
        subject = owner.clerk_user_id
        if settings.AUTH_PROVIDER != "clerk" or not subject:
            raise RuntimeError("Clerk is required for account deletion")
        from clerk_backend_api.models import ClerkBaseError

        try:
            removed = await clerk_client().users.delete_async(
                user_id=subject, timeout_ms=5000
            )
        except ClerkBaseError as exc:
            if exc.status_code != 404:
                raise AppException("Clerk account deletion failed", 503) from exc
        else:
            if not removed.deleted or removed.id not in (None, subject):
                raise AppException("Clerk account deletion failed", 503)

    paths = await db.scalars(
        select(Document.storage_path).where(Document.user_id == owner_id)
    )
    storage = get_storage()
    base = storage.base_dir.resolve()
    for path in paths:
        resolved = (base / path).resolve()
        if not resolved.is_relative_to(base) or resolved == base:
            raise RuntimeError("Invalid document path during account deletion")
        await storage.delete(path)

    await db.execute(delete(User).where(User.id == owner_id))
