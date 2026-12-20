"""Single-use, exact-file upload permissions. Never a general API session."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import select

from app.core.exceptions import AuthenticationError
from app.models.owned_auth import AuthSession, AuthTransaction
from app.services.owned_email_auth import EmailAuth
from app.services.owned_sessions import authenticate_session, digest, new_credential


class OwnedUploads:
    def __init__(self, keys):
        self.keys = keys
        self.email = EmailAuth(keys)

    async def issue(self, db, session, name, size, ocr, *, now=None):
        now = now or datetime.now(UTC)
        owner = await authenticate_session(db, session, now=now, touch=False)
        if not await self.email._admit(
            db, [("owner:" + str(owner.id), 20)], action="upload_permission", now=now
        ):
            return None
        token = new_credential("ft")
        tx = AuthTransaction(
            id=uuid4(),
            user_id=owner.id,
            purpose="sensitive_action",
            token_digest=digest(token, prefix="ft"),
            security_version=owner.security_version,
            created_at=now,
            expires_at=now + timedelta(minutes=2),
        )
        tx.context_ciphertext, tx.context_key_id = self.keys.seal(
            {
                "operation": "upload",
                "session": digest(session, prefix="fs"),
                "name": name,
                "size": size,
                "ocr": ocr,
            },
            purpose="transaction",
            row_id=tx.id,
        )
        db.add(tx)
        await db.flush()
        return token

    async def consume(self, db, permission, name, size, ocr, *, now=None):
        now = now or datetime.now(UTC)
        tx, user = await self.email._load(db, permission, now)
        if (
            tx is None
            or tx.purpose != "sensitive_action"
            or user is None
            or tx.context_ciphertext is None
        ):
            raise AuthenticationError("Upload permission expired")
        context = self.keys.open(
            tx.context_ciphertext,
            tx.context_key_id,
            purpose="transaction",
            row_id=tx.id,
        )
        session = await db.scalar(
            select(AuthSession).where(
                AuthSession.token_digest == context.get("session")
            )
        )
        if (
            context.get("operation") != "upload"
            or context.get("name") != name
            or context.get("size") != size
            or context.get("ocr") != ocr
            or session is None
            or session.user_id != user.id
            or session.revoked_at is not None
            or session.security_version != user.security_version
            or session.expires_at <= now
            or session.idle_expires_at <= now
        ):
            raise AuthenticationError("Upload permission expired")
        tx.consumed_at, tx.context_ciphertext, tx.context_key_id = now, None, None
        return user
