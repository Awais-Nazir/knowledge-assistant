import asyncio
from datetime import UTC, datetime

from sqlalchemy import delete, select

from app.core.database import AsyncSessionLocal, engine
from app.core.error_reporting import report_error
from app.core.logging import get_logger
from app.models.hosted import Appointment, VisitorLead, VisitorQuestion
from app.models.user import User
from app.services.account_deletion import purge_pending_account
from app.services.hosted_chat import inbox_cutoff
from app.workers.celery_app import celery_app

logger = get_logger(__name__)


async def delete_expired_questions() -> None:
    try:
        async with AsyncSessionLocal.begin() as db:
            await db.execute(
                delete(Appointment).where(Appointment.starts_at < inbox_cutoff())
            )
            await db.execute(
                delete(VisitorLead).where(VisitorLead.expiry() <= datetime.now(UTC))
            )
            await db.execute(
                delete(VisitorQuestion).where(
                    VisitorQuestion.created_at < inbox_cutoff()
                )
            )
    finally:
        await engine.dispose()


@celery_app.task(ignore_result=True)
def expire_visitor_questions() -> None:
    asyncio.run(delete_expired_questions())


async def purge_pending_accounts() -> None:
    try:
        async with AsyncSessionLocal() as db:
            pending = list(
                await db.scalars(
                    select(User.id)
                    .where(User.deletion_requested_at.is_not(None))
                    .order_by(User.deletion_requested_at)
                )
            )
        for owner_id in pending:
            try:
                async with AsyncSessionLocal.begin() as db:
                    await purge_pending_account(db, owner_id)
            except Exception as exc:
                logger.warning("Account deletion will retry")
                report_error("account.deletion", exc)
    finally:
        await engine.dispose()


@celery_app.task(ignore_result=True)
def purge_deleted_accounts() -> None:
    asyncio.run(purge_pending_accounts())
