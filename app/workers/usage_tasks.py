from datetime import datetime
from email.message import EmailMessage
from zoneinfo import ZoneInfo

from app.core.config import settings
from app.services.email import send_email
from app.workers.celery_app import celery_app


@celery_app.task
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
