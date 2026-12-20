from dataclasses import dataclass
from datetime import UTC, datetime

from app.models.user import User

MAX_QUESTION_LENGTH = 500


@dataclass(frozen=True, slots=True)
class PlanLimits:
    messages_per_day: int
    uploads_per_day: int
    stored_pdf_pages: int
    pdf_size_mb: int
    retention_days: int = 7
    ocr_pages: int = 5


FREE_LIMITS = PlanLimits(
    messages_per_day=50,
    uploads_per_day=3,
    stored_pdf_pages=10,
    pdf_size_mb=10,
)
PAID_LIMITS = {
    "starter": PlanLimits(50, 7, 50, 10, retention_days=30, ocr_pages=10),
    "pro": PlanLimits(50, 18, 200, 10, retention_days=60, ocr_pages=25),
    "business": PlanLimits(50, 40, 500, 10, retention_days=90, ocr_pages=50),
}
PLAN_LIMITS = {"free": FREE_LIMITS, "trial": FREE_LIMITS, **PAID_LIMITS}


def account_plan(user: User, *, now: datetime | None = None) -> tuple[str, PlanLimits]:
    now = now or datetime.now(UTC)
    plan = user.plan or "free"
    if getattr(user, "billing_enabled", False):
        if user.plan_expires_at and user.plan_expires_at <= now:
            return plan, PlanLimits(0, 0, 0, FREE_LIMITS.pdf_size_mb)
        if user.plan_expires_at and plan in PAID_LIMITS:
            return plan, PAID_LIMITS[plan]
        return plan, FREE_LIMITS
    return "free", FREE_LIMITS
