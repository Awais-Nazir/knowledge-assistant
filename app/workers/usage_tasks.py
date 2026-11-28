import asyncio
import logging
import smtplib
from datetime import datetime
from email.message import EmailMessage
from zoneinfo import ZoneInfo

from app.core.config import settings
from app.services.email import send_email
from app.services.usage_quota import QuotaReservation
from app.workers.celery_app import celery_app


async def finish_message(
    reservation: QuotaReservation,
    *,
    completed: bool,
    email: str,
    limit: int,
    time_zone: str,
) -> None:
    count = await asyncio.shield(reservation.settle(refund=not completed))
    if (
        not settings.SMTP_HOST
        or not settings.SMTP_FROM
        or count not in {limit * 4 // 5, limit}
    ):
        return
    try:
        await asyncio.to_thread(
            send_usage_alert.delay, email, count, limit, reservation.reset_at, time_zone
        )
    except Exception:
        logging.getLogger(__name__).warning("Could not queue a quota email")


@celery_app.task(
    autoretry_for=(OSError, smtplib.SMTPConnectError),
    retry_backoff=True,
    max_retries=3,
    ignore_result=True,
)
def send_usage_alert(
    email: str, completed: int, limit: int, reset_at: int, time_zone: str
) -> None:
    if not settings.SMTP_HOST or not settings.SMTP_FROM:
        return

    reset = datetime.fromtimestamp(reset_at, ZoneInfo(time_zone))
    message = EmailMessage()
    message["From"] = settings.SMTP_FROM
    message["To"] = email
    message["Subject"] = f"Folio daily usage: {completed * 100 // limit}% used"
    message.set_content(
        f"Your workspace has used {completed} of its {limit} daily messages.\n"
        f"Your allowance resets on {reset:%d %B at %H:%M} ({time_zone})."
    )
    send_email(message)
