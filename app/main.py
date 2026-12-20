import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.api.routers.account import router as account_router
from app.api.routers.activation import router as activation_router
from app.api.routers.appointments import router as appointments_router
from app.api.routers.auth import legacy_router
from app.api.routers.auth import router as auth_router
from app.api.routers.billing import router as billing_router
from app.api.routers.business import router as business_router
from app.api.routers.chat import router as chat_router
from app.api.routers.documents import router as documents_router
from app.api.routers.followup import router as followup_router
from app.api.routers.health import router as health_router
from app.api.routers.hosted import admin_router
from app.api.routers.hosted import owner_router as bot_router
from app.api.routers.hosted import router as hosted_router
from app.api.routers.imports import router as imports_router
from app.api.routers.knowledge import router as knowledge_router
from app.api.routers.owned_account import router as owned_account_router
from app.api.routers.owned_mfa_preview import router as owned_mfa_preview_router
from app.api.routers.owned_preview import router as owned_preview_router
from app.api.routers.public import router as public_router
from app.api.routers.recovery import router as recovery_router
from app.api.routers.usage import router as usage_router
from app.api.routers.whatsapp import router as whatsapp_router
from app.api.routers.widget import owner_router as widget_owner_router
from app.api.routers.widget import router as widget_router
from app.core.config import settings
from app.core.database import engine
from app.core.error_reporting import flush_error_reports, report_error
from app.core.exceptions import AppException
from app.core.logging import get_logger, setup_logging
from app.core.middleware import RequestLoggingMiddleware

logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    if settings.AUTH_PROVIDER == "owned":
        from urllib.parse import urlsplit

        from app.services.owned_auth_crypto import AuthKeys

        AuthKeys.from_settings(settings)
        gateway = settings.OWNED_AUTH_BFF_SECRET.get_secret_value()
        origin = urlsplit(settings.FRONTEND_URL)
        if (
            len(gateway) < 43
            or not gateway.isascii()
            or not origin.hostname
            or origin.username
            or origin.password
            or origin.path
            or origin.query
            or origin.fragment
            or origin.scheme not in {"http", "https"}
            or settings.is_production
            and origin.scheme != "https"
        ):
            raise RuntimeError("Configure the owned authentication gateway and origin")
    setup_logging(debug=settings.DEBUG)
    logger.info("application starting", env=settings.APP_ENV)

    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception as exc:
        report_error("api.startup", exc)
        await asyncio.to_thread(flush_error_reports)
        raise
    logger.info("database connection verified")

    try:
        yield
    finally:
        await engine.dispose()
        await asyncio.to_thread(flush_error_reports)
        logger.info("application shutting down")


app = FastAPI(
    title=settings.APP_NAME,
    version="0.1.0",
    description="Production-ready AI SaaS backend with modern RAG",
    docs_url="/docs" if not settings.is_production else None,
    redoc_url="/redoc" if not settings.is_production else None,
    lifespan=lifespan,
)

# ── Middleware ─────────────────────────────────────────────────
app.add_middleware(RequestLoggingMiddleware)


@app.middleware("http")
async def api_privacy_headers(request: Request, call_next):
    path = request.url.path
    visitor_route = path.startswith("/api/v1/hosted/")
    if visitor_route and request.method == "POST":
        length = request.headers.get("content-length", "")
        if (
            not length.isascii()
            or not length.isdecimal()
            or len(length) > 4
            or int(length) > (8192 if path == "/api/v1/hosted/leads" else 4096)
        ):
            return JSONResponse(
                status_code=413,
                content={"message": "Chat request is too large."},
                headers={
                    "Cache-Control": "no-store",
                    "X-Robots-Tag": "noindex, nofollow",
                    "X-Content-Type-Options": "nosniff",
                },
            )
    response = await call_next(request)
    if path.startswith("/api/v1/") and path != "/api/v1/product-info":
        current = response.headers.get("Cache-Control", "")
        if "no-store" not in {item.strip() for item in current.lower().split(",")}:
            response.headers["Cache-Control"] = (
                f"{current}, no-store" if current else "no-store"
            )
    response.headers["X-Content-Type-Options"] = "nosniff"
    if visitor_route:
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── Exception handlers ─────────────────────────────────────────
@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    if request.url.path.startswith(("/api/v1/hosted/", "/api/v1/bot/preview")):
        return JSONResponse(
            status_code=422,
            content={"message": "Check your chat request and try again."},
        )
    # Preserve field-level feedback without echoing passwords, tokens or PDF/chat input.
    return JSONResponse(
        status_code=422,
        content={
            "detail": [
                {key: error[key] for key in ("loc", "msg", "type")}
                for error in exc.errors()
            ]
        },
    )


@app.exception_handler(AppException)
async def app_exception_handler(request: Request, exc: AppException):
    report_error(
        "api.request",
        exc,
        route_template=getattr(request.scope.get("route"), "path", None),
    )
    logger.warning(
        "application exception",
        error_code=exc.error_code,
        message=exc.message,
        status_code=exc.status_code,
        path=request.url.path,
    )
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": True,
            "error_code": exc.error_code,
            "message": exc.message,
            "details": exc.details,
        },
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    report_error(
        "api.request",
        exc,
        route_template=getattr(request.scope.get("route"), "path", None),
    )
    logger.error(
        "unhandled exception", error_type=type(exc).__name__, path=request.url.path
    )
    return JSONResponse(
        status_code=500,
        content={
            "error": True,
            "error_code": "INTERNAL_ERROR",
            "message": "An unexpected error occurred"
            if settings.is_production
            else str(exc),
            "details": None,
        },
    )


app.include_router(health_router)
app.include_router(public_router, prefix="/api/v1")
app.include_router(recovery_router, prefix="/api/v1/auth")
app.include_router(auth_router, prefix="/api/v1")
app.include_router(account_router, prefix="/api/v1")
app.include_router(activation_router, prefix="/api/v1")
app.include_router(legacy_router, prefix="/api/v1")
app.include_router(documents_router, prefix="/api/v1")
app.include_router(chat_router, prefix="/api/v1")
app.include_router(usage_router, prefix="/api/v1")
app.include_router(hosted_router, prefix="/api/v1")
app.include_router(whatsapp_router, prefix="/api/v1")
app.include_router(appointments_router, prefix="/api/v1")
app.include_router(bot_router, prefix="/api/v1")
app.include_router(admin_router, prefix="/api/v1")
app.include_router(widget_router, prefix="/api/v1")
app.include_router(widget_owner_router, prefix="/api/v1")

app.include_router(business_router, prefix="/api/v1")

app.include_router(knowledge_router, prefix="/api/v1")

app.include_router(imports_router, prefix="/api/v1")

app.include_router(billing_router, prefix="/api/v1")
app.include_router(followup_router, prefix="/api/v1")

app.include_router(owned_preview_router, prefix="/api/v1")
app.include_router(owned_account_router, prefix="/api/v1")

app.include_router(owned_mfa_preview_router, prefix="/api/v1")
