"""Storage for the future owned-auth path; no public routes are enabled here."""

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, UUIDMixin


class AuthIdentity(UUIDMixin, Base):
    __tablename__ = "auth_identities"
    __table_args__ = (
        UniqueConstraint("provider", "issuer", "subject", name="uq_auth_identity"),
        CheckConstraint("provider = 'google'", name="ck_auth_identity_provider"),
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    provider: Mapped[str] = mapped_column(String(32))
    issuer: Mapped[str] = mapped_column(String(255))
    subject: Mapped[str] = mapped_column(String(255))
    linked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class AuthSession(UUIDMixin, Base):
    __tablename__ = "auth_sessions"
    __table_args__ = (
        CheckConstraint("length(token_digest) = 64", name="ck_auth_session_digest"),
        CheckConstraint(
            "security_version >= 0 AND mfa_revision >= 0",
            name="ck_auth_session_versions",
        ),
        CheckConstraint(
            "expires_at > created_at AND idle_expires_at <= expires_at AND "
            "idle_expires_at > created_at",
            name="ck_auth_session_expiry",
        ),
        CheckConstraint(
            "primary_method IN ('password','email_code','google')",
            name="ck_auth_session_primary",
        ),
        CheckConstraint(
            "mfa_method IS NULL OR mfa_method IN ('totp','email','recovery')",
            name="ck_auth_session_mfa",
        ),
        CheckConstraint(
            "mfa_method IS NULL OR mfa_verified_at IS NOT NULL",
            name="ck_auth_session_assurance",
        ),
        Index("ix_auth_session_expiry", "expires_at"),
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    token_digest: Mapped[str] = mapped_column(String(64), unique=True)
    security_version: Mapped[int] = mapped_column(Integer)
    mfa_revision: Mapped[int] = mapped_column(Integer)
    primary_method: Mapped[str] = mapped_column(String(32))
    mfa_method: Mapped[str | None] = mapped_column(String(32))
    mfa_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    primary_verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    idle_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AuthTransaction(UUIDMixin, Base):
    __tablename__ = "auth_transactions"
    __table_args__ = (
        CheckConstraint(
            "purpose IN ('signup','sign_in','google','password_reset','emai"
            "l_change','sensitive_action','mfa_enrollment')",
            name="ck_auth_tx_purpose",
        ),
        CheckConstraint("length(token_digest) = 64", name="ck_auth_tx_digest"),
        CheckConstraint(
            "failed_attempts >= 0 AND security_version >= 0", name="ck_auth_tx_counters"
        ),
        CheckConstraint("expires_at > created_at", name="ck_auth_tx_expiry"),
        CheckConstraint(
            "(context_ciphertext IS NULL) = (context_key_id IS NULL)",
            name="ck_auth_tx_context",
        ),
        CheckConstraint(
            "primary_method IS NULL OR primary_method IN ('password','email"
            "_code','google')",
            name="ck_auth_tx_primary",
        ),
        CheckConstraint(
            "mfa_method IS NULL OR mfa_method IN ('totp','email','recovery')",
            name="ck_auth_tx_mfa",
        ),
        Index("ix_auth_tx_expiry", "expires_at"),
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    purpose: Mapped[str] = mapped_column(String(32))
    token_digest: Mapped[str] = mapped_column(String(64), unique=True)
    security_version: Mapped[int] = mapped_column(Integer, server_default="0")
    primary_method: Mapped[str | None] = mapped_column(String(32))
    primary_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    mfa_method: Mapped[str | None] = mapped_column(String(32))
    mfa_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    mfa_revision: Mapped[int | None] = mapped_column(Integer)
    context_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary)
    context_key_id: Mapped[str | None] = mapped_column(String(64))
    failed_attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AuthChallenge(UUIDMixin, Base):
    __tablename__ = "auth_challenges"
    __table_args__ = (
        UniqueConstraint("transaction_id", "purpose", name="uq_auth_challenge_purpose"),
        CheckConstraint(
            "purpose IN ('email_verify','email_login','password_reset','ema"
            "il_change','mfa_email','mfa_email_enroll')",
            name="ck_auth_challenge_purpose",
        ),
        CheckConstraint("length(code_digest) = 64", name="ck_auth_challenge_digest"),
        CheckConstraint(
            "generation > 0 AND failed_attempts >= 0", name="ck_auth_challenge_counters"
        ),
        CheckConstraint("expires_at > created_at", name="ck_auth_challenge_expiry"),
    )
    transaction_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("auth_transactions.id", ondelete="CASCADE"), index=True
    )
    purpose: Mapped[str] = mapped_column(String(32))
    code_digest: Mapped[str] = mapped_column(String(64))
    hash_key_id: Mapped[str] = mapped_column(String(64))
    generation: Mapped[int] = mapped_column(Integer, server_default="1")
    failed_attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    next_send_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class UserMfa(Base):
    __tablename__ = "user_mfa"
    __table_args__ = (
        CheckConstraint("revision >= 0", name="ck_user_mfa_revision"),
        CheckConstraint("failed_attempts >= 0", name="ck_user_mfa_attempts"),
        CheckConstraint(
            "(totp_ciphertext IS NULL) = (totp_key_id IS NULL)", name="ck_user_mfa_key"
        ),
        CheckConstraint(
            "totp_enabled = (totp_ciphertext IS NOT NULL)", name="ck_user_mfa_active"
        ),
        CheckConstraint(
            "(pending_ciphertext IS NULL) = (pending_key_id IS NULL) AND (p"
            "ending_ciphertext IS NULL) = (pending_expires_at IS NULL)",
            name="ck_user_mfa_pending",
        ),
        CheckConstraint(
            "last_used_step IS NULL OR last_used_step >= 0", name="ck_user_mfa_step"
        ),
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    totp_enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    email_enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    revision: Mapped[int] = mapped_column(Integer, server_default="0")
    failed_attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    totp_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary)
    totp_key_id: Mapped[str | None] = mapped_column(String(64))
    pending_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary)
    pending_key_id: Mapped[str | None] = mapped_column(String(64))
    pending_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_used_step: Mapped[int | None] = mapped_column(BigInteger)
    enrolled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MfaRecoveryCode(UUIDMixin, Base):
    __tablename__ = "mfa_recovery_codes"
    __table_args__ = (
        CheckConstraint("length(code_digest) = 64", name="ck_mfa_recovery_digest"),
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    set_id: Mapped[uuid.UUID] = mapped_column(index=True)
    code_digest: Mapped[str] = mapped_column(String(64), unique=True)
    hash_key_id: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AuthSecurityEvent(UUIDMixin, Base):
    __tablename__ = "auth_security_events"
    __table_args__ = (Index("ix_auth_event_created", "created_at"),)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
    event_type: Mapped[str] = mapped_column(String(64))
    succeeded: Mapped[bool] = mapped_column(Boolean)
    correlation_id: Mapped[uuid.UUID | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class AuthEmailOutbox(UUIDMixin, Base):
    __tablename__ = "auth_email_outbox"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending','sending','sent','failed','cancelled')",
            name="ck_auth_mail_status",
        ),
        CheckConstraint(
            "template IN ('email_verify','email_login','password_reset','em"
            "ail_change','mfa_email','mfa_email_enroll','security_notice')",
            name="ck_auth_mail_template",
        ),
        CheckConstraint("attempts >= 0", name="ck_auth_mail_attempts"),
        CheckConstraint("expires_at > created_at", name="ck_auth_mail_expiry"),
        Index("ix_auth_mail_due", "status", "next_attempt_at"),
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    transaction_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("auth_transactions.id", ondelete="CASCADE"), index=True
    )
    challenge_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("auth_challenges.id", ondelete="CASCADE"), index=True
    )
    dedupe_id: Mapped[uuid.UUID] = mapped_column(unique=True)
    template: Mapped[str] = mapped_column(String(32))
    payload_ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    payload_key_id: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error_code: Mapped[str | None] = mapped_column(String(64))
