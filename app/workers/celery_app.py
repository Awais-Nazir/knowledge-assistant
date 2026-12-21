from celery import Celery
from celery.signals import task_failure, worker_process_shutdown, worker_shutdown

from app.core.config import settings
from app.core.error_reporting import flush_error_reports, report_error

celery_app = Celery(
    "knowledge_assistant",
    broker=settings.CELERY_BROKER_URL,
    backend=settings.CELERY_RESULT_BACKEND,
    include=[
        "app.workers.embedding_tasks",
        "app.workers.hosted_tasks",
        "app.workers.whatsapp_tasks",
        "app.workers.usage_tasks",
        "app.workers.owned_auth_tasks",
        "app.workers.activation_tasks",
    ],
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
    beat_schedule={
        "send-activation-emails": {
            "task": "app.workers.activation_tasks.send_pending_activation_emails",
            "schedule": 60,
            "options": {"expires": 60},
        },
        "owned-auth-maintenance": {
            "task": "app.workers.owned_auth_tasks.maintain_owned_auth",
            "schedule": 15,
            "options": {"expires": 15},
        },
        "expire-visitor-questions": {
            "task": "app.workers.hosted_tasks.expire_visitor_questions",
            "schedule": 900,
            "options": {"expires": 900},
        },
        "purge-deleted-accounts": {
            "task": "app.workers.hosted_tasks.purge_deleted_accounts",
            "schedule": 60,
            "options": {"expires": 60},
        },
    },
)


if settings.WHATSAPP_APP_SECRET.get_secret_value():
    celery_app.conf.beat_schedule["appointment-care"] = {
        "task": "app.workers.whatsapp_tasks.appointment_care",
        "schedule": 60,
        "options": {"expires": 55},
    }
    celery_app.conf.beat_schedule["whatsapp-inbox"] = {
        "task": "app.workers.whatsapp_tasks.process_inbox",
        "schedule": 3,
        "options": {"expires": 3},
    }


@task_failure.connect
def report_task_failure(sender=None, exception=None, **_fields):
    task_name = getattr(sender, "name", "")
    if task_name.startswith("app.workers.") and isinstance(exception, Exception):
        report_error(task_name, exception)


@worker_process_shutdown.connect
@worker_shutdown.connect
def flush_worker_reports(**_fields):
    flush_error_reports()
