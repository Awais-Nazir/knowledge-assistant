from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
import pytest
from app.core.plans import account_plan
from app.services.subscriptions import plan_catalog
from app.core.config import settings


@pytest.mark.parametrize(
    "plan,days,pages,imports,ocr",
    [
        ("trial", 7, 10, 3, 5),
        ("starter", 30, 50, 7, 10),
        ("pro", 60, 200, 18, 25),
        ("business", 90, 500, 40, 50),
    ],
)
def test_plan_policy(plan, days, pages, imports, ocr):
    now = datetime.now(UTC)
    owner = SimpleNamespace(
        plan=plan, billing_enabled=True, plan_expires_at=now + timedelta(days=1)
    )
    limits = account_plan(owner, now=now)[1]
    assert (
        limits.retention_days,
        limits.stored_pdf_pages,
        limits.uploads_per_day,
        limits.ocr_pages,
    ) == (days, pages, imports, ocr)
    if plan != "trial":
        with (
            patch.object(settings, "ENABLE_OCR", True),
            patch.object(settings, "OCR_MAX_PAGES", 50),
            patch("shutil.which", return_value="tesseract"),
        ):
            offer = plan_catalog()[plan]
            assert (
                offer["retention_days"],
                offer["max_pdf_pages"],
                offer["max_uploads_per_day"],
                offer["ocr_max_pages"],
            ) == (days, pages, imports, ocr)
    assert account_plan(owner, now=owner.plan_expires_at)[1].uploads_per_day == 0
    owner.billing_enabled = False
    assert account_plan(owner, now=now)[1].stored_pdf_pages == 10
