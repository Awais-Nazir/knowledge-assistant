"""Bounded owned-auth mail and retention. Never retry ambiguous provider sends."""

import asyncio
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select

from app.core.config import settings
from app.core.database import AsyncSessionLocal, engine
from app.models.owned_auth import (
    AuthEmailOutbox,
    AuthSecurityEvent,
    AuthSession,
    AuthTransaction,
)
from app.services.owned_auth_crypto import AuthKeys
from app.services.owned_auth_mail import dispatch_one, expire_payloads
from app.services.owned_mfa import MfaService
from app.workers.celery_app import celery_app


async def maintenance():
    if settings.AUTH_PROVIDER != "owned":
        return
    try:
        keys = AuthKeys.from_settings(settings)
        await expire_payloads(AsyncSessionLocal)
        async with AsyncSessionLocal.begin() as db:
            await MfaService(keys).expire_pending(db)
            now = datetime.now(UTC)
            # Bounded batches avoid long maintenance transactions on a small instance.
            for model, predicate in [
                (AuthEmailOutbox, AuthEmailOutbox.expires_at < now - timedelta(days=7)),
                (AuthTransaction, AuthTransaction.expires_at < now - timedelta(days=7)),
                (AuthSession, AuthSession.expires_at < now - timedelta(days=30)),
                (
                    AuthSecurityEvent,
                    AuthSecurityEvent.created_at < now - timedelta(days=30),
                ),
            ]:
                ids = (
                    select(model.id)
                    .where(predicate)
                    .limit(100)
                    .with_for_update(skip_locked=True)
                )
                await db.execute(delete(model).where(model.id.in_(ids)))
        if settings.OWNED_AUTH_SEND_EMAIL:
            for _ in range(5):
                if not await dispatch_one(AsyncSessionLocal, keys):
                    break
    finally:
        await engine.dispose()


@celery_app.task(ignore_result=True)
def maintain_owned_auth():
    asyncio.run(maintenance())
