"""owned_auth_storage

Revision ID: f02920261212
Revises: f02820261211
Create Date: 2026-12-12 12:23:49.870230

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f02920261212"
down_revision: str | Sequence[str] | None = "f02820261211"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    # Reviewed: additive auth storage only; preserve unrelated indexes.
    op.create_table(
        "auth_identities",
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("issuer", sa.String(length=255), nullable=False),
        sa.Column("subject", sa.String(length=255), nullable=False),
        sa.Column(
            "linked_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.CheckConstraint("provider = 'google'", name="ck_auth_identity_provider"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("provider", "issuer", "subject", name="uq_auth_identity"),
    )
    op.create_index(
        op.f("ix_auth_identities_user_id"), "auth_identities", ["user_id"], unique=False
    )
    op.create_table(
        "auth_security_events",
        sa.Column("user_id", sa.UUID(), nullable=True),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("succeeded", sa.Boolean(), nullable=False),
        sa.Column("correlation_id", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_auth_event_created", "auth_security_events", ["created_at"], unique=False
    )
    op.create_index(
        op.f("ix_auth_security_events_user_id"),
        "auth_security_events",
        ["user_id"],
        unique=False,
    )
    op.create_table(
        "auth_sessions",
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("token_digest", sa.String(length=64), nullable=False),
        sa.Column("security_version", sa.Integer(), nullable=False),
        sa.Column("mfa_revision", sa.Integer(), nullable=False),
        sa.Column("primary_method", sa.String(length=32), nullable=False),
        sa.Column("mfa_method", sa.String(length=32), nullable=True),
        sa.Column("mfa_verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("primary_verified_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("idle_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.CheckConstraint(
            "mfa_method IS NULL OR mfa_method IN ('totp','email','recovery')",
            name="ck_auth_session_mfa",
        ),
        sa.CheckConstraint(
            "primary_method IN ('password','email_code','google')",
            name="ck_auth_session_primary",
        ),
        sa.CheckConstraint(
            "expires_at > created_at AND idle_expires_at <= expires_at AND "
            "idle_expires_at > created_at",
            name="ck_auth_session_expiry",
        ),
        sa.CheckConstraint("length(token_digest) = 64", name="ck_auth_session_digest"),
        sa.CheckConstraint(
            "mfa_method IS NULL OR mfa_verified_at IS NOT NULL",
            name="ck_auth_session_assurance",
        ),
        sa.CheckConstraint(
            "security_version >= 0 AND mfa_revision >= 0",
            name="ck_auth_session_versions",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_digest"),
    )
    op.create_index(
        "ix_auth_session_expiry", "auth_sessions", ["expires_at"], unique=False
    )
    op.create_index(
        op.f("ix_auth_sessions_user_id"), "auth_sessions", ["user_id"], unique=False
    )
    op.create_table(
        "auth_transactions",
        sa.Column("user_id", sa.UUID(), nullable=True),
        sa.Column("purpose", sa.String(length=32), nullable=False),
        sa.Column("token_digest", sa.String(length=64), nullable=False),
        sa.Column("security_version", sa.Integer(), server_default="0", nullable=False),
        sa.Column("primary_method", sa.String(length=32), nullable=True),
        sa.Column("primary_verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("mfa_method", sa.String(length=32), nullable=True),
        sa.Column("mfa_verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("mfa_revision", sa.Integer(), nullable=True),
        sa.Column("context_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("context_key_id", sa.String(length=64), nullable=True),
        sa.Column("failed_attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.CheckConstraint(
            "mfa_method IS NULL OR mfa_method IN ('totp','email','recovery')",
            name="ck_auth_tx_mfa",
        ),
        sa.CheckConstraint(
            "primary_method IS NULL OR primary_method IN ('password','email"
            "_code','google')",
            name="ck_auth_tx_primary",
        ),
        sa.CheckConstraint(
            "purpose IN ('signup','sign_in','google','password_reset','emai"
            "l_change','sensitive_action','mfa_enrollment')",
            name="ck_auth_tx_purpose",
        ),
        sa.CheckConstraint(
            "(context_ciphertext IS NULL) = (context_key_id IS NULL)",
            name="ck_auth_tx_context",
        ),
        sa.CheckConstraint("expires_at > created_at", name="ck_auth_tx_expiry"),
        sa.CheckConstraint(
            "failed_attempts >= 0 AND security_version >= 0", name="ck_auth_tx_counters"
        ),
        sa.CheckConstraint("length(token_digest) = 64", name="ck_auth_tx_digest"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_digest"),
    )
    op.create_index(
        op.f("ix_auth_transactions_user_id"),
        "auth_transactions",
        ["user_id"],
        unique=False,
    )
    op.create_index(
        "ix_auth_tx_expiry", "auth_transactions", ["expires_at"], unique=False
    )
    op.create_table(
        "mfa_recovery_codes",
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("set_id", sa.Uuid(), nullable=False),
        sa.Column("code_digest", sa.String(length=64), nullable=False),
        sa.Column("hash_key_id", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.CheckConstraint("length(code_digest) = 64", name="ck_mfa_recovery_digest"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("code_digest"),
    )
    op.create_index(
        op.f("ix_mfa_recovery_codes_set_id"),
        "mfa_recovery_codes",
        ["set_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_mfa_recovery_codes_user_id"),
        "mfa_recovery_codes",
        ["user_id"],
        unique=False,
    )
    op.create_table(
        "user_mfa",
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column(
            "totp_enabled",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "email_enabled",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column("revision", sa.Integer(), server_default="0", nullable=False),
        sa.Column("totp_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("totp_key_id", sa.String(length=64), nullable=True),
        sa.Column("pending_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("pending_key_id", sa.String(length=64), nullable=True),
        sa.Column("pending_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_used_step", sa.BigInteger(), nullable=True),
        sa.Column("enrolled_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "(pending_ciphertext IS NULL) = (pending_key_id IS NULL) AND (p"
            "ending_ciphertext IS NULL) = (pending_expires_at IS NULL)",
            name="ck_user_mfa_pending",
        ),
        sa.CheckConstraint(
            "(totp_ciphertext IS NULL) = (totp_key_id IS NULL)", name="ck_user_mfa_key"
        ),
        sa.CheckConstraint(
            "last_used_step IS NULL OR last_used_step >= 0", name="ck_user_mfa_step"
        ),
        sa.CheckConstraint("revision >= 0", name="ck_user_mfa_revision"),
        sa.CheckConstraint(
            "totp_enabled = (totp_ciphertext IS NOT NULL)", name="ck_user_mfa_active"
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id"),
    )
    op.create_table(
        "auth_challenges",
        sa.Column("transaction_id", sa.UUID(), nullable=False),
        sa.Column("purpose", sa.String(length=32), nullable=False),
        sa.Column("code_digest", sa.String(length=64), nullable=False),
        sa.Column("hash_key_id", sa.String(length=64), nullable=False),
        sa.Column("generation", sa.Integer(), server_default="1", nullable=False),
        sa.Column("failed_attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("next_send_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.CheckConstraint(
            "purpose IN ('email_verify','email_login','password_reset','ema"
            "il_change','mfa_email','mfa_email_enroll')",
            name="ck_auth_challenge_purpose",
        ),
        sa.CheckConstraint("expires_at > created_at", name="ck_auth_challenge_expiry"),
        sa.CheckConstraint(
            "generation > 0 AND failed_attempts >= 0", name="ck_auth_challenge_counters"
        ),
        sa.CheckConstraint("length(code_digest) = 64", name="ck_auth_challenge_digest"),
        sa.ForeignKeyConstraint(
            ["transaction_id"], ["auth_transactions.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "transaction_id", "purpose", name="uq_auth_challenge_purpose"
        ),
    )
    op.create_index(
        op.f("ix_auth_challenges_transaction_id"),
        "auth_challenges",
        ["transaction_id"],
        unique=False,
    )
    op.create_table(
        "auth_email_outbox",
        sa.Column("user_id", sa.UUID(), nullable=True),
        sa.Column("transaction_id", sa.UUID(), nullable=True),
        sa.Column("challenge_id", sa.UUID(), nullable=True),
        sa.Column("dedupe_id", sa.Uuid(), nullable=False),
        sa.Column("template", sa.String(length=32), nullable=False),
        sa.Column("payload_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("payload_key_id", sa.String(length=64), nullable=False),
        sa.Column(
            "status", sa.String(length=16), server_default="pending", nullable=False
        ),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_code", sa.String(length=64), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.CheckConstraint(
            "status IN ('pending','sending','sent','failed','cancelled')",
            name="ck_auth_mail_status",
        ),
        sa.CheckConstraint(
            "template IN ('email_verify','email_login','password_reset','em"
            "ail_change','mfa_email','mfa_email_enroll','security_notice')",
            name="ck_auth_mail_template",
        ),
        sa.CheckConstraint("attempts >= 0", name="ck_auth_mail_attempts"),
        sa.CheckConstraint("expires_at > created_at", name="ck_auth_mail_expiry"),
        sa.ForeignKeyConstraint(
            ["challenge_id"], ["auth_challenges.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["transaction_id"], ["auth_transactions.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("dedupe_id"),
    )
    op.create_index(
        op.f("ix_auth_email_outbox_challenge_id"),
        "auth_email_outbox",
        ["challenge_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_auth_email_outbox_transaction_id"),
        "auth_email_outbox",
        ["transaction_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_auth_email_outbox_user_id"),
        "auth_email_outbox",
        ["user_id"],
        unique=False,
    )
    op.create_index(
        "ix_auth_mail_due",
        "auth_email_outbox",
        ["status", "next_attempt_at"],
        unique=False,
    )
    op.add_column(
        "users",
        sa.Column("email_verified_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "users",
        sa.Column("password_changed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "users",
        sa.Column("security_version", sa.Integer(), server_default="0", nullable=False),
    )

    op.create_check_constraint(
        "ck_user_security_version", "users", "security_version >= 0"
    )


def downgrade() -> None:
    """Downgrade schema."""
    # Reviewed: additive auth storage only; preserve unrelated indexes.
    op.drop_constraint("ck_user_security_version", "users", type_="check")
    op.drop_column("users", "security_version")
    op.drop_column("users", "password_changed_at")
    op.drop_column("users", "email_verified_at")
    op.drop_index("ix_auth_mail_due", table_name="auth_email_outbox")
    op.drop_index(op.f("ix_auth_email_outbox_user_id"), table_name="auth_email_outbox")
    op.drop_index(
        op.f("ix_auth_email_outbox_transaction_id"), table_name="auth_email_outbox"
    )
    op.drop_index(
        op.f("ix_auth_email_outbox_challenge_id"), table_name="auth_email_outbox"
    )
    op.drop_table("auth_email_outbox")
    op.drop_index(
        op.f("ix_auth_challenges_transaction_id"), table_name="auth_challenges"
    )
    op.drop_table("auth_challenges")
    op.drop_table("user_mfa")
    op.drop_index(
        op.f("ix_mfa_recovery_codes_user_id"), table_name="mfa_recovery_codes"
    )
    op.drop_index(op.f("ix_mfa_recovery_codes_set_id"), table_name="mfa_recovery_codes")
    op.drop_table("mfa_recovery_codes")
    op.drop_index("ix_auth_tx_expiry", table_name="auth_transactions")
    op.drop_index(op.f("ix_auth_transactions_user_id"), table_name="auth_transactions")
    op.drop_table("auth_transactions")
    op.drop_index(op.f("ix_auth_sessions_user_id"), table_name="auth_sessions")
    op.drop_index("ix_auth_session_expiry", table_name="auth_sessions")
    op.drop_table("auth_sessions")
    op.drop_index(
        op.f("ix_auth_security_events_user_id"), table_name="auth_security_events"
    )
    op.drop_index("ix_auth_event_created", table_name="auth_security_events")
    op.drop_table("auth_security_events")
    op.drop_index(op.f("ix_auth_identities_user_id"), table_name="auth_identities")
    op.drop_table("auth_identities")
