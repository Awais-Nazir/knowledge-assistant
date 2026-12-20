"""PostgreSQL capacity ledger. Pending requests stay charged after a crash."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import select

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.exceptions import AppException
from app.models.billing import QuestionReservation, SubscriptionPeriod
from app.models.user import User

DEFAULT_CATALOG = {
    "starter": {"price_pkr": 3499, "questions": 1000},
    "pro": {"price_pkr": 6999, "questions": 3000},
    "business": {"price_pkr": 14999, "questions": 8000},
}


def plan_catalog():
    import shutil

    from app.core.plans import PAID_LIMITS

    enabled = settings.ENABLE_OCR and bool(shutil.which("tesseract"))
    return {
        key: {
            **plan,
            "retention_days": PAID_LIMITS[key].retention_days,
            "max_pdf_pages": PAID_LIMITS[key].stored_pdf_pages,
            "max_uploads_per_day": PAID_LIMITS[key].uploads_per_day,
            "ocr_max_pages": min(settings.OCR_MAX_PAGES, PAID_LIMITS[key].ocr_pages)
            if enabled
            else 0,
        }
        for key, plan in catalog().items()
    }


def catalog():
    import json

    try:
        value = (
            json.loads(settings.BILLING_PLANS_JSON)
            if settings.BILLING_PLANS_JSON
            else DEFAULT_CATALOG
        )
        if set(value) != set(DEFAULT_CATALOG) or any(
            type(plan.get(key)) is not int or not 1 <= plan[key] <= 1_000_000
            for plan in value.values()
            for key in ("price_pkr", "questions")
        ):
            raise ValueError
        return value
    except (ValueError, TypeError, AttributeError):
        raise AppException(
            "Plan configuration is unavailable. Contact support.", 503
        ) from None


async def start_trial(db, user):
    if not settings.NEW_SIGNUP_TRIALS:
        return
    now = datetime.now(UTC)
    user.billing_enabled = True
    user.plan = "trial"
    user.plan_expires_at = now + timedelta(days=14)
    db.add(
        SubscriptionPeriod(
            user_id=user.id,
            plan="trial",
            starts_at=now,
            ends_at=user.plan_expires_at,
            questions=100,
        )
    )


async def current_period(db, user_id, *, now=None, lock=False):
    now = now or datetime.now(UTC)
    query = (
        select(SubscriptionPeriod)
        .where(
            SubscriptionPeriod.user_id == user_id,
            SubscriptionPeriod.starts_at <= now,
        )
        .order_by(SubscriptionPeriod.starts_at.desc())
        .limit(1)
    )
    if lock:
        query = query.with_for_update()
    return await db.scalar(query)


@dataclass(frozen=True, slots=True)
class PeriodReservation:
    reservation_id: UUID
    reset_at: int
    periodic: bool = True

    async def settle(self, *, refund=False):
        async with AsyncSessionLocal.begin() as db:
            reservation = await db.scalar(
                select(QuestionReservation)
                .where(
                    QuestionReservation.id == self.reservation_id,
                )
                .with_for_update()
            )
            if reservation is None or reservation.state != "pending":
                return 0
            period = await db.scalar(
                select(SubscriptionPeriod)
                .where(
                    SubscriptionPeriod.id == reservation.period_id,
                )
                .with_for_update()
            )
            if refund:
                field = "used" if reservation.bucket == "included" else "prepaid_used"
                setattr(period, field, getattr(period, field) - 1)
            reservation.state = "refunded" if refund else "committed"
            return period.used + period.prepaid_used


async def reserve_period_question(user_id, *, now=None):
    now = now or datetime.now(UTC)
    async with AsyncSessionLocal.begin() as db:
        # Also serializes manual grants and requests across all public/private surfaces.
        await db.execute(select(User.id).where(User.id == user_id).with_for_update())
        period = await current_period(db, user_id, now=now, lock=True)
        if period is None or period.ends_at <= now:
            raise AppException(
                "This workspace’s trial or subscription has ended. "
                "Contact the business directly.",
                403,
                "SUBSCRIPTION_EXPIRED",
            )
        if period.used < period.questions:
            bucket = "included"
            period.used += 1
        elif period.prepaid_used < period.prepaid:
            bucket = "prepaid"
            period.prepaid_used += 1
        else:
            raise AppException(
                "This workspace’s question allowance is used up. "
                "Contact the business directly.",
                429,
                "QUESTION_ALLOWANCE_EXHAUSTED",
            )
        reservation_id = uuid4()
        db.add(
            QuestionReservation(id=reservation_id, period_id=period.id, bucket=bucket)
        )
        return PeriodReservation(reservation_id, int(period.ends_at.timestamp()))


async def billing_status(db, user):
    now = datetime.now(UTC)
    period = await current_period(db, user.id) if user.billing_enabled else None
    return {
        "mode": "period" if user.billing_enabled else "legacy",
        "plan": period.plan if period else user.plan,
        "active": not user.billing_enabled or bool(period and period.ends_at > now),
        "starts_at": period.starts_at if period else None,
        "ends_at": period.ends_at if period else None,
        "questions": period.questions if period else None,
        "used": period.used if period else None,
        "prepaid": period.prepaid if period else 0,
        "prepaid_used": period.prepaid_used if period else 0,
        "plans": plan_catalog(),
        "period_days": 30,
        "trial_days": 14,
        "trial_questions": 100,
        "support_email": "support@saswares.com",
        "payment_method": "request_details_manual_verification",
    }
