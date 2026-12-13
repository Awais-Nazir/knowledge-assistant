from datetime import UTC, datetime

from app.core.exceptions import AppException
from app.models.user import User

DEMO_REVIEW_HOURS = 24


def activation_pending(owner: User) -> bool:
    return getattr(owner, "activation_status", None) == "pending"


def require_activation(owner: User) -> None:
    if activation_pending(owner):
        raise AppException(
            "Activation is still in progress. You can finish setup and test privately. "
            "Public sharing and website chat will be available after approval. "
            f"Demo review estimate: within {DEMO_REVIEW_HOURS} hours.",
            403,
            "ACTIVATION_PENDING",
        )


def activation_profile(owner: User) -> dict:
    return {
        "status": getattr(owner, "activation_status", None) or "not_required",
        "plan": getattr(owner, "activation_plan", None),
        "requested_at": getattr(owner, "activation_requested_at", None),
        "activated_at": getattr(owner, "activated_at", None),
        "email_sent": bool(getattr(owner, "activation_email_sent_at", None)),
        "demo": True,
        "review_hours": DEMO_REVIEW_HOURS,
    }


def request_demo_activation(owner: User, plan: str) -> None:
    # Refreshes/back navigation must never revoke an approved activation.
    if getattr(owner, "activation_status", None) == "active":
        return
    owner.activation_status = "pending"
    owner.activation_plan = plan
    if not getattr(owner, "activation_requested_at", None):
        owner.activation_requested_at = datetime.now(UTC)


def approve_demo_activation(owner: User) -> None:
    if getattr(owner, "activation_status", None) == "active":
        return
    if not activation_pending(owner):
        raise AppException("There is no pending activation to approve.", 409)
    owner.activation_status = "active"
    owner.activated_at = datetime.now(UTC)
    # Deliberately no plan/credit mutation: demo approval is not a verified purchase.
