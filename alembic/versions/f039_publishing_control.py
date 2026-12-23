"""Restore the public chat switch and protect it from accidental removal."""

from alembic import op

revision = "f03920261226"
down_revision = "f03820261225"


def upgrade():
    # Restore the most recent admin decision if available. Existing settings win.
    op.execute("""
        INSERT INTO public_bot_control (id, paused)
        VALUES (1, COALESCE((
            SELECT paused FROM public_bot_audit
            ORDER BY created_at DESC, paused DESC LIMIT 1
        ), FALSE))
        ON CONFLICT (id) DO NOTHING
    """)
    op.execute("""
        CREATE FUNCTION folio_keep_public_bot_control() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Keep the publishing switch. Update paused instead.'
                USING ERRCODE = '23514';
        END
        $$
    """)
    op.execute("""
        CREATE TRIGGER keep_public_bot_control
        BEFORE DELETE OR TRUNCATE ON public_bot_control
        FOR EACH STATEMENT EXECUTE FUNCTION folio_keep_public_bot_control()
    """)


def downgrade():
    # Retain the current admin decision across rollbacks.
    op.execute("DROP TRIGGER keep_public_bot_control ON public_bot_control")
    op.execute("DROP FUNCTION folio_keep_public_bot_control()")
