from decimal import Decimal
from functools import lru_cache
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        hide_input_in_errors=True,
    )

    # ── Application ────────────────────────────────────────
    APP_NAME: str = "Knowledge Assistant"
    APP_ENV: str = "development"
    DEBUG: bool = True
    SECRET_KEY: str
    ALLOWED_ORIGINS: str = "http://localhost:3000,http://localhost:8000"
    SENTRY_DSN: SecretStr = SecretStr("")

    # ── Database ───────────────────────────────────────────
    DATABASE_URL: str

    # ── Redis ──────────────────────────────────────────────
    REDIS_URL: str = "redis://localhost:6379/0"

    # ── Auth ───────────────────────────────────────────────
    NEW_SIGNUP_TRIALS: bool = True
    BILLING_PLANS_JSON: str = ""
    AUTH_PROVIDER: Literal["legacy", "clerk", "owned"] = "legacy"
    OWNED_AUTH_SEND_EMAIL: bool = False
    OWNED_AUTH_PREVIEW_ENABLED: bool = False
    OWNED_AUTH_PREVIEW_SEND_EMAIL: bool = False
    OWNED_AUTH_BFF_SECRET: SecretStr = SecretStr("")
    OWNED_AUTH_KEYS_JSON: SecretStr = SecretStr("")
    OWNED_AUTH_ACTIVE_KEY_ID: str = ""
    OWNED_AUTH_RATE_KEY: SecretStr = SecretStr("")
    GOOGLE_CLIENT_ID: str = ""
    GOOGLE_CLIENT_SECRET: SecretStr = SecretStr("")
    GOOGLE_REDIRECT_URI: str = "https://app.saswares.com/api/auth/google/callback"
    CLERK_ISSUER_URL: str = ""
    CLERK_SECRET_KEY: SecretStr = SecretStr("")
    CLERK_WEBHOOK_SIGNING_SECRET: SecretStr = SecretStr("")
    CLERK_AUTHORIZED_PARTIES: str = "http://localhost:3000"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    # ── File Storage ───────────────────────────────────────
    STORAGE_BACKEND: str = "local"
    LOCAL_UPLOAD_DIR: str = "uploads"
    ENABLE_OCR: bool = True
    OCR_MAX_PAGES: int = Field(default=50, ge=1, le=50)
    MAX_PDF_PAGES: int = 500
    MAX_DOCUMENT_CHUNKS: int = 5000
    PRICING_DESCRIPTION: str = (
        "Free preview. No payment required; workspace limits apply."
    )
    FRONTEND_URL: str = "http://localhost:3000"
    EMAIL_PROVIDER: Literal["smtp", "ses"] = "smtp"
    AUTH_EMAIL_FROM: str = "Folio Accounts <accounts@saswares.com>"
    NOTIFICATION_EMAIL_FROM: str = "Folio <hello@saswares.com>"
    EMAIL_REPLY_TO: str = ""
    AWS_DEFAULT_REGION: str = ""
    AWS_ACCESS_KEY_ID: SecretStr = SecretStr("")
    AWS_SECRET_ACCESS_KEY: SecretStr = SecretStr("")
    AWS_SESSION_TOKEN: SecretStr = SecretStr("")
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USERNAME: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM: str = ""
    SMTP_STARTTLS: bool = True
    SUPPORT_EMAIL: str = ""

    # ── RAG Providers ──────────────────────────────────────
    EMBEDDER_PROVIDER: str = "openai"
    EMBEDDER_MODEL: str = "text-embedding-3-small"
    LLM_PROVIDER: str = "openai"
    LLM_MODEL: str = "gpt-6-luna"
    RERANKER_PROVIDER: str = "flashrank"
    HOSTED_MIN_DENSE_SIMILARITY: float | None = Field(default=None, ge=0, le=1)
    WHATSAPP_APP_SECRET: SecretStr = SecretStr("")
    WHATSAPP_VERIFY_TOKEN: SecretStr = SecretStr("")
    WHATSAPP_VOICE: bool = False
    WHATSAPP_APP_ID: str = ""
    WHATSAPP_CONFIG_ID: str = ""
    WHATSAPP_TOKEN_KEY: SecretStr = SecretStr("")
    WHATSAPP_NUMBERS: SecretStr = SecretStr("{}")
    WHATSAPP_GRAPH_VERSION: str = Field(default="v25.0", pattern=r"^v\d+\.\d+$")
    HOSTED_BOT_HOURLY_LIMIT: int = Field(default=25, ge=1)
    ENABLE_LIVE_PUBLIC_DEMO: bool = False
    AI_MONTHLY_BUDGET_USD: Decimal = Field(default=Decimal("95"), gt=0)
    AI_DAILY_ACCOUNT_TOKENS: int = Field(default=300_000, gt=0)

    # ── API Keys ───────────────────────────────────────────
    OPENAI_API_KEY: str = ""
    ANTHROPIC_API_KEY: str = ""
    COHERE_API_KEY: str = ""

    # ── Ollama ─────────────────────────────────────────────
    OLLAMA_BASE_URL: str = "http://localhost:11434"

    # ── Celery ─────────────────────────────────────────────
    CELERY_BROKER_URL: str = "redis://localhost:6379/1"
    CELERY_RESULT_BACKEND: str = "redis://localhost:6379/2"

    # ── Computed properties ────────────────────────────────
    @property
    def allowed_origins_list(self) -> list[str]:
        return [origin.strip() for origin in self.ALLOWED_ORIGINS.split(",")]

    @property
    def clerk_authorized_parties(self) -> list[str]:
        return [
            o.strip() for o in self.CLERK_AUTHORIZED_PARTIES.split(",") if o.strip()
        ]

    @model_validator(mode="after")
    def validate_clerk_config(self) -> "Settings":
        if self.AUTH_PROVIDER == "clerk":
            issuer = urlsplit(self.CLERK_ISSUER_URL.rstrip("/"))
            if (
                issuer.scheme != "https"
                or not issuer.hostname
                or issuer.username is not None
                or issuer.path
                or issuer.query
                or issuer.fragment
            ):
                raise ValueError("CLERK_ISSUER_URL must be the HTTPS Clerk origin")
            if (
                not self.CLERK_SECRET_KEY.get_secret_value()
                or not self.clerk_authorized_parties
            ):
                raise ValueError(
                    "Clerk requires its server secret and authorized origins"
                )
        return self

    @property
    def is_production(self) -> bool:
        return self.APP_ENV == "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
