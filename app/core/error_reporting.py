import logging
import re
from functools import lru_cache
from pathlib import Path
from traceback import walk_tb

from sentry_sdk import Client

from app.core.config import settings
from app.core.exceptions import AppException

_APP_DIR = Path(__file__).resolve().parents[1]
_LOGGER = logging.getLogger(__name__)
_EVENT_FIELDS = (
    "event_id",
    "timestamp",
    "platform",
    "level",
    "environment",
    "exception",
    "tags",
)


def _allow_event_fields(event: dict, _hint: dict) -> dict:
    # The private client only receives events constructed by report_error.
    return {field: event[field] for field in _EVENT_FIELDS if field in event}


@lru_cache(maxsize=1)
def _client() -> Client | None:
    dsn = settings.SENTRY_DSN.get_secret_value().strip()
    if not dsn:
        return None
    try:
        return Client(
            dsn=dsn,
            environment=settings.APP_ENV,
            debug=False,
            default_integrations=False,
            traces_sample_rate=None,
            before_send_log=lambda _log, _hint: None,
            before_send_metric=lambda _metric, _hint: None,
            auto_session_tracking=False,
            send_client_reports=False,
            transport_queue_size=20,
            spotlight=False,
            before_send=_allow_event_fields,
        )
    except Exception:
        _LOGGER.warning("Sentry error reporting could not be initialized")
        return None


def report_error(
    operation: str, exc: Exception, *, route_template: str | None = None
) -> str | None:
    """Send an exception type and Folio stack locations without exception text."""
    if isinstance(exc, AppException):
        if exc.status_code < 500 or exc.error_code == "AI_MONTHLY_BUDGET":
            return None
        exc = exc.__cause__ or exc.__context__ or exc

    client = _client()
    if client is None:
        return None

    try:
        frames = []
        for frame, line in walk_tb(exc.__traceback__):
            code = frame.f_code
            path = Path(code.co_filename).absolute()
            if path.is_relative_to(_APP_DIR):
                frames.append(
                    {
                        "filename": path.relative_to(_APP_DIR.parent).as_posix(),
                        "function": code.co_name,
                        "lineno": line,
                        "in_app": True,
                    }
                )

        exception_type = type(exc).__name__
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,79}", exception_type):
            exception_type = "Exception"
        tags = {"operation": operation}
        if route_template:
            tags["route"] = route_template

        error = {"type": exception_type, "value": operation}
        if frames:
            error["stacktrace"] = {"frames": frames[-20:]}

        return client.capture_event(
            {
                "level": "error",
                "exception": {"values": [error]},
                "tags": tags,
            }
        )
    except Exception:
        _LOGGER.warning("Sentry could not queue an error report")
        return None


def flush_error_reports() -> None:
    if not _client.cache_info().currsize:
        return
    client = _client()
    if client is not None:
        try:
            client.flush(timeout=2)
        except Exception:
            _LOGGER.warning("Sentry could not flush queued error reports")


if __name__ == "__main__":
    try:
        raise RuntimeError("Synthetic monitoring check")
    except RuntimeError as exc:
        event_id = report_error("folio.monitoring_test", exc)
    if event_id is None:
        raise SystemExit("Sentry is unavailable or SENTRY_DSN is missing.")
    flush_error_reports()
    print(f"Queued synthetic Sentry event {event_id}. Check the event in Sentry.")
