from celery import Celery

from app.core.config import settings

celery_app = Celery(
    "knowledge_assistant",
    broker=settings.CELERY_BROKER_URL,
    backend=settings.CELERY_RESULT_BACKEND,
    include=[
        "app.workers.embedding_tasks",
        "app.workers.hosted_tasks",
        "app.workers.usage_tasks",
    ],
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
    beat_schedule={
        "expire-visitor-questions": {
            "task": "app.workers.hosted_tasks.expire_visitor_questions",
            "schedule": 900,
            "options": {"expires": 900},
        }
    },
)
