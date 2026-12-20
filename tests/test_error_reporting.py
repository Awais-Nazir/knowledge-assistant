from unittest.mock import patch

import pytest
from pydantic import SecretStr
from sentry_sdk import Client, new_scope
from sentry_sdk.transport import Transport

from app.core import error_reporting
from app.core.config import settings
from app.core.exceptions import AppException
from app.workers import celery_app

PRIVATE_TEXT = "Fictitious visitor health detail and password"


class RecordingTransport(Transport):
    def __init__(self):
        super().__init__()
        self.envelopes = []

    def capture_envelope(self, envelope):
        self.envelopes.append(envelope)


@pytest.fixture
def transport():
    recording = RecordingTransport()
    error_reporting._client.cache_clear()
    try:
        with (
            patch.object(
                settings, "SENTRY_DSN", SecretStr("https://test@example.invalid/1")
            ),
            patch.object(
                error_reporting,
                "Client",
                side_effect=lambda **options: Client(transport=recording, **options),
            ),
        ):
            yield recording
    finally:
        error_reporting._client.cache_clear()


def test_error_envelope_keeps_safe_diagnostics_and_excludes_request_data(transport):
    with new_scope() as scope:
        scope.set_user({"email": "private@example.test"})
        scope.set_extra("payload", PRIVATE_TEXT)
        try:
            raise RuntimeError(PRIVATE_TEXT)
        except RuntimeError as exc:
            event_id = error_reporting.report_error(
                "api.request", exc, route_template="/api/v1/documents/{document_id}"
            )

    [envelope] = transport.envelopes
    event = envelope.get_event()
    assert event["event_id"] == event_id
    assert event["tags"] == {
        "operation": "api.request",
        "route": "/api/v1/documents/{document_id}",
    }
    assert event["exception"]["values"] == [
        {"type": "RuntimeError", "value": "api.request"}
    ]
    assert PRIVATE_TEXT.encode() not in envelope.serialize()
    assert b"private@example.test" not in envelope.serialize()
    assert (
        not {"request", "extra", "user", "contexts", "server_name", "breadcrumbs"}
        & event.keys()
    )


def test_expected_api_failures_are_not_sent(transport):
    error_reporting.report_error("api.request", AppException("Routine error", 422))
    error_reporting.report_error(
        "chat.private", AppException("Monthly budget hit", 503, "AI_MONTHLY_BUDGET")
    )
    assert not transport.envelopes


def test_worker_failure_sends_diagnostics_without_task_arguments(transport):
    class DocumentTask:
        name = "app.workers.embedding_tasks.process_document"

    celery_app.task_failure.send(
        sender=DocumentTask(),
        exception=ValueError(PRIVATE_TEXT),
        args=(PRIVATE_TEXT,),
        kwargs={"token": PRIVATE_TEXT},
    )
    [envelope] = transport.envelopes
    assert envelope.get_event()["tags"]["operation"] == DocumentTask.name
    assert PRIVATE_TEXT.encode() not in envelope.serialize()
