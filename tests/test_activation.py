from datetime import UTC, datetime
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from app.api.deps import get_current_active_user, get_current_user
from app.api.routers.activation import DemoActivationRequest
from app.core.database import get_db
from app.core.exceptions import AppException
from app.main import app
from app.services.activation import (
    activation_pending,
    activation_profile,
    approve_demo_activation,
    request_demo_activation,
    require_activation,
)
from app.services.hosted_chat import public_target, verify_publisher
from app.workers.activation_tasks import activation_message


def owner():
    return SimpleNamespace(
        id=uuid4(),
        email="customer@example.org",
        role="user",
        plan="free",
        plan_expires_at=None,
        is_active=True,
        clerk_user_id="clerk_test",
        activation_status="not_required",
        activation_plan=None,
        activation_requested_at=None,
        activated_at=None,
        activation_email_sent_at=None,
    )


class ActivationTests(IsolatedAsyncioTestCase):
    def test_demo_request_survives_refresh_and_does_not_grant_paid_entitlement(self):
        user = owner()
        request_demo_activation(user, "pro")
        requested = user.activation_requested_at
        request_demo_activation(user, "pro")
        self.assertEqual(user.activation_requested_at, requested)
        self.assertTrue(activation_pending(user))
        self.assertEqual(user.plan, "free")
        self.assertIsNone(user.plan_expires_at)
        self.assertEqual(activation_profile(user)["plan"], "pro")
        self.assertEqual(activation_profile(user)["review_hours"], 24)

    async def test_pending_blocks_cached_publishing(
        self,
    ):
        user = owner()
        request_demo_activation(user, "starter")
        with self.assertRaises(AppException) as error:
            await verify_publisher(user, allow_cached=True)
        self.assertEqual(error.exception.status_code, 403)
        self.assertEqual(error.exception.error_code, "ACTIVATION_PENDING")

    def test_approval_unlocks_launch_without_automatic_payment_or_paid_quota(self):
        user = owner()
        request_demo_activation(user, "business")
        approve_demo_activation(user)
        approved = user.activated_at
        require_activation(user)
        request_demo_activation(user, "business")
        approve_demo_activation(user)
        self.assertEqual(user.activation_status, "active")
        self.assertEqual(user.activated_at, approved)
        self.assertEqual(user.plan, "free")
        self.assertFalse(activation_profile(user)["email_sent"])
        user.activation_email_sent_at = datetime.now(UTC)
        self.assertTrue(activation_profile(user)["email_sent"])

    def test_existing_accounts_are_not_gated_and_unrequested_approval_is_rejected(self):
        user = owner()
        require_activation(user)
        with self.assertRaises(AppException):
            approve_demo_activation(user)

    def test_demo_endpoint_rejects_real_payment_or_unrecognized_plan(self):
        for data in [
            {"plan": "free", "demo": True},
            {"plan": "pro", "demo": False},
            {"plan": "pro"},
        ]:
            with self.assertRaises(ValidationError):
                DemoActivationRequest.model_validate(data)

    def test_email_is_an_activation_notice_not_a_purchase_confirmation(self):
        user = owner()
        message = activation_message(user)
        self.assertEqual(message["To"], user.email)
        self.assertIn("ready to publish", message["Subject"])
        self.assertIn("/dashboard/chatbot", message.get_content())
        self.assertIn("does not charge you", message.get_content())

    async def test_owner_request_is_saved_but_owner_cannot_approve_themselves(self):
        user = owner()
        db = AsyncMock()
        db.scalar.return_value = user
        app.dependency_overrides[get_current_active_user] = lambda: user
        app.dependency_overrides[get_current_user] = lambda: user
        app.dependency_overrides[get_db] = lambda: db
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.post(
                    "/api/v1/activation/demo", json={"plan": "pro", "demo": True}
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["status"], "pending")
                db.commit.assert_awaited_once()
                denied = await client.post(
                    f"/api/v1/admin/activations/{user.id}/approve-demo"
                )
                self.assertEqual(denied.status_code, 403)
                user.role = "admin"
                approved = await client.post(
                    f"/api/v1/admin/activations/{user.id}/approve-demo"
                )
                self.assertEqual(approved.status_code, 200)
                self.assertEqual(approved.json()["status"], "active")
        finally:
            app.dependency_overrides.clear()

    async def test_public_resolution_is_blocked_even_without_publisher_verification(
        self,
    ):
        user = owner()
        request_demo_activation(user, "starter")
        db = AsyncMock()
        db.execute.return_value.one_or_none = lambda: (SimpleNamespace(), user)
        with patch(
            "app.services.hosted_chat.public_bots_paused",
            new=AsyncMock(return_value=False),
        ):
            with self.assertRaises(AppException) as error:
                await public_target(db, "demo-link", verify=False)
        self.assertEqual(error.exception.status_code, 404)

    async def test_pending_owner_can_still_test_the_private_preview(self):
        from app.api.routers.hosted import preview_target

        user = owner()
        request_demo_activation(user, "pro")
        with (
            patch(
                "app.api.routers.hosted.owner_bot",
                new=AsyncMock(return_value=SimpleNamespace()),
            ),
            patch(
                "app.api.routers.hosted.ready_sources",
                new=AsyncMock(return_value=[uuid4()]),
            ),
        ):
            target = await preview_target(AsyncMock(), user)
        self.assertTrue(target.preview)

    async def test_email_delivery_failure_stays_queued_and_can_retry(self):
        from app.core.config import settings
        from app.workers.activation_tasks import deliver_activation_emails

        user = owner()
        request_demo_activation(user, "starter")
        approve_demo_activation(user)
        db = AsyncMock()
        db.scalars.return_value = [user]
        transaction = AsyncMock()
        transaction.__aenter__.return_value = db
        factory = SimpleNamespace(begin=lambda: transaction)
        with (
            patch("app.workers.activation_tasks.email_ready", return_value=True),
            patch.object(settings, "SMTP_FROM", "support@example.test"),
            patch("app.workers.activation_tasks.AsyncSessionLocal", factory),
            patch(
                "app.workers.activation_tasks.engine",
                SimpleNamespace(dispose=AsyncMock()),
            ),
            patch(
                "app.workers.activation_tasks.asyncio.to_thread",
                new=AsyncMock(side_effect=RuntimeError("offline")),
            ),
        ):
            await deliver_activation_emails()
        self.assertIsNone(user.activation_email_sent_at)
        with (
            patch("app.workers.activation_tasks.email_ready", return_value=True),
            patch.object(settings, "SMTP_FROM", "support@example.test"),
            patch("app.workers.activation_tasks.AsyncSessionLocal", factory),
            patch(
                "app.workers.activation_tasks.engine",
                SimpleNamespace(dispose=AsyncMock()),
            ),
            patch("app.workers.activation_tasks.asyncio.to_thread", new=AsyncMock()),
        ):
            await deliver_activation_emails()
        self.assertIsNotNone(user.activation_email_sent_at)

    async def test_owned_verified_publisher_does_not_depend_on_clerk(self):
        from app.core.config import settings
        from app.services.hosted_chat import publisher_eligible

        user = owner()
        user.clerk_user_id = None
        user.email_verified_at = datetime.now(UTC)
        user.deletion_requested_at = None
        with patch.object(settings, "AUTH_PROVIDER", "owned"):
            self.assertTrue(publisher_eligible(user))
            self.assertEqual(await verify_publisher(user), user.email)
            user.email_verified_at = None
            self.assertFalse(publisher_eligible(user))
            with self.assertRaises(AppException):
                await verify_publisher(user)
