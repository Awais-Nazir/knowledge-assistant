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


FREE_LIMITS = PlanLimits(
    messages_per_day=50,
    uploads_per_day=3,
    stored_pdf_pages=10,
    pdf_size_mb=10,
)
# Paid allowances will be enabled here after pricing and pilot usage are reviewed.
PLAN_LIMITS = {"free": FREE_LIMITS}


def account_plan(user: User, *, now: datetime | None = None) -> tuple[str, PlanLimits]:
    now = now or datetime.now(UTC)
    plan = user.plan or "free"
    if plan not in PLAN_LIMITS or (
        user.plan_expires_at and user.plan_expires_at <= now
    ):
        return "free", FREE_LIMITS
    return plan, PLAN_LIMITS[plan]
