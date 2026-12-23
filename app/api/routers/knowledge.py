import asyncio
import io
import logging
import uuid
from contextlib import suppress
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, UploadFile
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import Headers

from app.api.deps import get_current_active_user
from app.core.database import get_db
from app.core.exceptions import AppException, NotFoundError
from app.core.plans import account_plan
from app.models.bot import Bot, BotSource
from app.models.chunk import DocumentChunk
from app.models.document import Document, DocumentStatus
from app.models.user import User
from app.schemas.document import DocumentResponse
from app.services.document_service import _document_pages, document_service
from app.services.usage_quota import reserve_daily_usage
from app.storage.local import get_storage

router = APIRouter(prefix="/knowledge", tags=["business knowledge"])
logger = logging.getLogger(__name__)


class KnowledgeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=5, max_length=500)
    answer: str = Field(min_length=2, max_length=4000)
    kind: Literal["faq", "correction"] = "faq"

    @field_validator("question", "answer", mode="before")
    @classmethod
    def clean_text(cls, value):
        if isinstance(value, str):
            value = value.strip()
            if "\x00" in value:
                raise ValueError("Remove unsupported control characters.")
        return value

    def content(self):
        return f"Question: {self.question}\nAnswer: {self.answer}\n".encode()


class KnowledgeUpdate(KnowledgeInput):
    confirm_unpublish: bool = False
    revision: datetime


@router.get("")
async def list_knowledge(
    db: AsyncSession = Depends(get_db),
    owner: User = Depends(get_current_active_user),
):
    documents = await db.scalars(
        select(Document)
        .where(
            Document.user_id == owner.id,
            Document.source_kind.in_(("faq", "correction")),
        )
        .order_by(Document.created_at.desc())
    )
    return [DocumentResponse.model_validate(row) for row in documents]


@router.post("", status_code=201, response_model=DocumentResponse)
async def create_knowledge(
    data: KnowledgeInput,
    db: AsyncSession = Depends(get_db),
    owner: User = Depends(get_current_active_user),
):
    file = UploadFile(
        io.BytesIO(data.content()),
        filename=data.question[:120] + ".txt",
        headers=Headers({"content-type": "text/plain"}),
    )
    return await document_service.upload(
        db,
        owner,
        file,
        source_kind=data.kind,
        question=data.question,
        answer=data.answer,
    )


@router.put("/{source_id}", response_model=DocumentResponse)
async def edit_knowledge(
    source_id: uuid.UUID,
    data: KnowledgeUpdate,
    db: AsyncSession = Depends(get_db),
    owner: User = Depends(get_current_active_user),
):
    active = await db.scalar(
        select(User.is_active).where(User.id == owner.id).with_for_update()
    )
    if not active:
        raise AppException("Account is unavailable.", 403)
    # Use the same bot-before-document lock order as publishing.
    bot = await db.scalar(select(Bot).where(Bot.user_id == owner.id).with_for_update())
    source = await db.scalar(
        select(Document)
        .where(
            Document.id == source_id,
            Document.user_id == owner.id,
            Document.source_kind.in_(("faq", "correction")),
        )
        .with_for_update()
    )
    if source is None:
        raise NotFoundError("Knowledge source", source_id)
    if (
        bot
        and not data.confirm_unpublish
        and await db.scalar(
            select(BotSource.document_id).where(
                BotSource.bot_id == bot.id, BotSource.document_id == source.id
            )
        )
    ):
        raise AppException(
            "This answer is shared. Create a private replacement first.",
            409,
        )
    if source.updated_at != data.revision:
        raise AppException("This answer changed. Reload before editing.", 409)
    if source.status not in (DocumentStatus.READY, DocumentStatus.FAILED):
        raise AppException("Wait for this answer to finish processing.", 409)
    content = data.content()
    _, limits = account_plan(owner)
    pages = _document_pages(content, "text/plain", limits.stored_pdf_pages)
    used = await document_service.stored_pdf_pages(db, owner)
    old_pages = 0 if source.status == DocumentStatus.FAILED else source.page_count or 0
    if used - old_pages + pages > limits.stored_pdf_pages:
        raise AppException("This answer exceeds your knowledge storage limit.", 422)
    quota = await reserve_daily_usage(owner.id, owner.time_zone, "knowledge_edits", 20)
    storage = get_storage()
    previous_path = source.storage_path
    new_path = f"users/{owner.id}/documents/{uuid.uuid4()}.txt"
    committed = False
    try:
        await storage.save(content, new_path)
        source.storage_path = new_path
        source.filename = new_path.rsplit("/", 1)[1]
        source.original_name = data.question[:120] + ".txt"
        source.source_kind = data.kind
        source.question = data.question
        source.answer = data.answer
        source.file_size = len(content)
        source.page_count = pages
        source.status = DocumentStatus.PENDING
        source.error_message = None
        source.chunk_count = 0
        await db.execute(
            delete(DocumentChunk).where(DocumentChunk.document_id == source.id)
        )
        await db.execute(
            delete(BotSource).where(
                BotSource.document_id == source.id, BotSource.user_id == owner.id
            )
        )
        if bot:
            bot.publication_revision = uuid.uuid4()
            bot.hosted_session_revision = uuid.uuid4()
            remaining = await db.scalar(
                select(BotSource.document_id).where(BotSource.bot_id == bot.id).limit(1)
            )
            if remaining is None:
                bot.hosted_link_enabled = False
                bot.widget_enabled = False
        await db.commit()
        committed = True
        with suppress(OSError):
            await storage.delete(previous_path)
        from app.workers.embedding_tasks import process_document

        try:
            await asyncio.to_thread(process_document.delay, str(source.id))
        except Exception:
            source.status = DocumentStatus.FAILED
            source.error_message = (
                "Processing queue unavailable. Edit and save to retry."
            )
            await db.commit()
            raise AppException(source.error_message, 503) from None
        await db.refresh(source)
        return DocumentResponse.model_validate(source)
    except Exception:
        if not committed:
            await db.rollback()
            await storage.delete(new_path)
        raise
    finally:
        await asyncio.shield(quota.settle(refund=not committed))
