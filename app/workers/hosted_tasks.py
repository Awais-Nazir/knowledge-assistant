import asyncio

from sqlalchemy import delete

from app.core.database import AsyncSessionLocal, engine
from app.models.hosted import VisitorQuestion
from app.services.hosted_chat import inbox_cutoff
from app.workers.celery_app import celery_app


async def delete_expired_questions() -> None:
    try:
        async with AsyncSessionLocal.begin() as db:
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
