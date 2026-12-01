import asyncio
import logging
import smtplib
from datetime import datetime
from email.message import EmailMessage
from html import escape
from zoneinfo import ZoneInfo

from app.core import brand_tokens as brand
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

    send_email(usage_alert_message(email, completed, limit, reset_at, time_zone))


def usage_alert_message(
    email: str, completed: int, limit: int, reset_at: int, time_zone: str
) -> EmailMessage:
    reset = datetime.fromtimestamp(reset_at, ZoneInfo(time_zone))
    percent = completed * 100 // limit
    title = (
        "Your daily message limit has been reached"
        if completed >= limit
        else f"You’ve used {percent}% of today’s messages"
    )
    usage_line = f"Your workspace has used {completed} of its {limit} daily messages."
    reset_line = f"Your allowance resets on {reset:%d %B at %H:%M} ({time_zone})."
    usage_url = f"{settings.FRONTEND_URL.rstrip('/')}/dashboard/usage"
    message = EmailMessage()
    message["From"] = settings.SMTP_FROM
    message["To"] = email
    message["Subject"] = f"Folio | {title}"
    message.set_content(
        f"{title}\n\n{usage_line}\n{reset_line}\n\nView usage: {usage_url}\n"
    )
    message.add_alternative(
        f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
</head>
<body style="margin:0;padding:0;background-color:{brand.PAPER};color:{brand.INK};
             font-family:{brand.BODY_FONT};">
<table role="presentation" width="100%" cellpadding="0"
       cellspacing="0" bgcolor="{brand.PAPER}">
  <tr><td align="center" style="padding:24px 12px;">
    <!--[if mso]><table role="presentation" width="552"
        cellpadding="0" cellspacing="0"><tr><td><![endif]-->
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0"
           bgcolor="{brand.PANEL}" style="max-width:552px;border:1px solid {brand.EDGE};
                                          border-radius:12px;overflow:hidden;">
      <tr><td bgcolor="{brand.HEADER}" style="padding:16px 24px;
                    color:{brand.HEADER_INK};font:26px/1.2 {brand.DISPLAY_FONT};">
        Folio
      </td></tr>
      <tr><td style="padding:24px;color:{brand.INK};font:16px/1.6 {brand.BODY_FONT};">
        <h1 style="margin:0 0 16px;font:30px/1.15 {brand.DISPLAY_FONT};">
          {escape(title)}
        </h1>
        <p style="margin:0 0 8px;">{escape(usage_line)}</p>
        <p style="margin:0 0 20px;color:{brand.MUTED_INK};">{escape(reset_line)}</p>
        <table role="presentation" cellpadding="0" cellspacing="0"><tr>
          <td bgcolor="{brand.ACTION}" style="padding:12px 18px;border-radius:8px;">
            <a href="{escape(usage_url, quote=True)}"
              style="color:{brand.ACTION_INK};font:bold 16px {brand.BODY_FONT};
                     text-decoration:underline;">View usage</a>
          </td>
        </tr></table>
      </td></tr>
    </table>
    <!--[if mso]></td></tr></table><![endif]-->
  </td></tr>
</table>
</body></html>""",
        subtype="html",
    )
    return message
