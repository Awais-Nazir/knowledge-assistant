import asyncio
from datetime import UTC, datetime
from email.message import EmailMessage

from sqlalchemy import select

from app.core.config import settings
from app.core.database import AsyncSessionLocal, engine
from app.core.logging import get_logger
from app.models.user import User
from app.services.email import email_ready, send_email, sender_for
from app.workers.celery_app import celery_app

logger = get_logger(__name__)


def activation_message(owner: User) -> EmailMessage:
    message = EmailMessage()
    message["From"] = sender_for("notification")
    message["To"] = owner.email
    message["Subject"] = "Your Folio workspace is ready to publish"
    message.set_content(
        "Your demo workspace activation has been approved. "
        "Your saved setup is ready.\n\n"
        "You can now publish your shareable link and enable the website widget:\n"
        f"{settings.FRONTEND_URL.rstrip('/')}/dashboard/chatbot\n\n"
        "Demo activation does not charge you or purchase a paid plan."
    )
    return message


async def deliver_activation_emails() -> None:
    if not email_ready("notification"):
        return
    try:
        # Durable retry: approvals remain in this query until delivery succeeds.
        async with AsyncSessionLocal.begin() as db:
            owners = await db.scalars(
                select(User)
                .where(
                    User.activation_status == "active",
                    User.activation_email_sent_at.is_(None),
                    User.activated_at.is_not(None),
                    User.is_active.is_(True),
                    User.deletion_requested_at.is_(None),
                )
                .order_by(User.activated_at)
                .limit(20)
                .with_for_update(skip_locked=True)
            )
            for owner in owners:
                try:
                    await asyncio.to_thread(send_email, activation_message(owner))
                except Exception:
                    logger.warning("Activation email will retry")
                    continue
                owner.activation_email_sent_at = datetime.now(UTC)
    finally:
        await engine.dispose()


@celery_app.task(ignore_result=True)
def send_pending_activation_emails() -> None:
    asyncio.run(deliver_activation_emails())
