"""Grant capacity only after an operator independently verifies a bank/Raast receipt."""

import argparse
import asyncio
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.core.database import AsyncSessionLocal
from app.models.billing import PaymentVerification, SubscriptionPeriod
from app.models.user import User
from app.services.subscriptions import catalog, current_period


async def verify_payment(db, *, email, plan, amount, reference, operator, prepaid=0):
    if (
        not reference.strip()
        or len(reference) > 160
        or not operator.strip()
        or len(operator) > 120
    ):
        raise ValueError("A payment reference and verifier are required.")
    if type(amount) is not int or amount <= 0:
        raise ValueError("A positive verified PKR amount is required.")
    user = await db.scalar(
        select(User).where(User.email == email.lower()).with_for_update()
    )
    if user is None or not user.is_active:
        raise ValueError("Active account not found.")
    if await db.scalar(
        select(PaymentVerification.id).where(
            PaymentVerification.reference == reference.strip()
        )
    ):
        raise ValueError("This payment reference has already been applied.")
    now = datetime.now(UTC)
    current = await current_period(db, user.id, lock=True)
    if prepaid and plan:
        raise ValueError("Choose a subscription or prepaid capacity, not both.")
    if prepaid:
        if (
            not 1 <= prepaid <= 100_000
            or current is None
            or current.plan == "trial"
            or current.ends_at <= now
        ):
            raise ValueError(
                "Prepaid capacity requires an active paid period; "
                "maximum 100,000 questions."
            )
        period = current
        period.prepaid += prepaid
        quantity = prepaid
    else:
        offer = catalog().get(plan)
        if not offer or amount != offer["price_pkr"]:
            raise ValueError("The verified amount must match the selected plan.")
        starts = now
        if current and current.plan != "trial" and current.ends_at > now:
            if current.plan != plan:
                raise ValueError(
                    "Change plans at expiry; an active paid plan "
                    "cannot be replaced silently."
                )
            # Queue renewals after every already-confirmed period, avoiding overlap.
            latest_end = await db.scalar(
                select(SubscriptionPeriod.ends_at)
                .where(
                    SubscriptionPeriod.user_id == user.id,
                )
                .order_by(SubscriptionPeriod.ends_at.desc())
                .limit(1)
            )
            starts = max(now, latest_end)
        period = SubscriptionPeriod(
            user_id=user.id,
            plan=plan,
            starts_at=starts,
            ends_at=starts + timedelta(days=30),
            questions=offer["questions"],
        )
        db.add(period)
        await db.flush()
        quantity = offer["questions"]
        user.billing_enabled = True
        user.plan = plan
        user.plan_expires_at = period.ends_at
    db.add(
        PaymentVerification(
            user_id=user.id,
            period_id=period.id,
            reference=reference.strip(),
            verified_by=operator.strip(),
            amount_pkr=amount,
            kind="prepaid" if prepaid else "subscription",
            questions=quantity,
        )
    )
    await db.flush()
    return period


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--email", required=True)
    parser.add_argument("--plan", choices=list(catalog()))
    parser.add_argument("--amount-pkr", type=int, required=True)
    parser.add_argument("--reference", required=True)
    parser.add_argument("--verified-by", required=True)
    parser.add_argument("--prepaid-questions", type=int, default=0)
    parser.add_argument(
        "--confirmed",
        action="store_true",
        required=True,
        help="I independently checked receipt, amount, payer and reference.",
    )
    args = parser.parse_args()
    if not args.plan and not args.prepaid_questions:
        parser.error("Choose a plan or prepaid question quantity.")
    async with AsyncSessionLocal.begin() as db:
        period = await verify_payment(
            db,
            email=args.email,
            plan=args.plan,
            amount=args.amount_pkr,
            reference=args.reference,
            operator=args.verified_by,
            prepaid=args.prepaid_questions,
        )
        print(
            f"Verified capacity recorded. Period ends {period.ends_at.isoformat()}. "
            "No automatic renewal or charge."
        )
    from app.core.database import engine

    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
