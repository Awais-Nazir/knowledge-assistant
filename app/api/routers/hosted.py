import asyncio
import hashlib
import re
import secrets
import uuid
from contextlib import aclosing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user, require_admin
from app.core.config import settings
from app.core.database import get_db
from app.core.error_reporting import report_error
from app.core.exceptions import AppException
from app.core.plans import MAX_QUESTION_LENGTH, account_plan
from app.core.rate_limit import rate_limit
from app.core.sse import encode_event
from app.models.bot import Bot, BotSource
from app.models.business import BusinessProfile
from app.models.document import Document, DocumentStatus
from app.models.hosted import PublicBotAudit, PublicBotControl, VisitorQuestion
from app.models.user import User
from app.rag.grounding import asks_for_model_instructions
from app.rag.hosted_answer import (
    PRIVATE_QUESTION,
    answer_hosted,
    contains_contact_details,
)
from app.rag.hybrid_retriever import PrivateDocumentScope, PublishedBotScope
from app.rag.pipeline import rank_chunks
from app.services.activation import activation_pending
from app.services.ai_usage import ai_usage_context
from app.services.appointments import availability
from app.services.hosted_chat import (
    HostedTarget,
    inbox_cutoff,
    open_session,
    public_bots_paused,
    public_profile,
    public_target,
    publication_pause_reason,
    publisher_eligible,
    ready_sources,
    require_publishing,
    session_expired,
    session_history,
    verify_publisher,
)
from app.services.subscriptions import reserve_period_question
from app.services.usage_quota import reserve_daily_usage
from app.services.widget import WidgetAccent
from app.workers.usage_tasks import finish_message

router = APIRouter(prefix="/hosted", tags=["hosted chat"])
owner_router = APIRouter(prefix="/bot", tags=["owner chatbot"])
admin_router = APIRouter(prefix="/admin/public-bots", tags=["admin"])
Owner = Annotated[User, Depends(get_current_active_user)]
Admin = Annotated[User, Depends(require_admin)]
Database = Annotated[AsyncSession, Depends(get_db)]
ChatToken = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{43}$")]


class HostedLink(BaseModel):
    slug: ChatToken


class Question(BaseModel):
    session: ChatToken
    message: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True, min_length=1, max_length=MAX_QUESTION_LENGTH
        ),
    ]


class VisitorQuestionRequest(Question, HostedLink):
    pass


class BotSettings(BaseModel):
    display_name: Annotated[
        str, StringConstraints(strip_whitespace=True, max_length=100)
    ]
    greeting: Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)]
    fallback_message: Annotated[
        str, StringConstraints(strip_whitespace=True, max_length=300)
    ]
    subtitle: (
        Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)] | None
    ) = None
    hosted_accent: WidgetAccent | None = None
    source_ids: list[uuid.UUID] = Field(max_length=100)
    confirm_public: bool = False
    revision: uuid.UUID


class PublishRequest(BaseModel):
    enabled: bool


class AdminState(BaseModel):
    paused: bool


async def owner_bot(db: AsyncSession, owner: User, *, lock: bool = False) -> Bot:
    query = (
        select(Bot)
        .where(Bot.user_id == owner.id)
        .execution_options(populate_existing=True)
    )
    bot = await db.scalar(query.with_for_update() if lock else query)
    if bot is None:
        raise AppException("Your workspace chatbot is unavailable.", 404)
    return bot


async def owner_profile(db: AsyncSession, owner: User, bot: Bot) -> dict:
    pause_reason = await publication_pause_reason(db)
    return {
        **public_profile(bot, owner),
        "source_ids": await ready_sources(db, bot),
        "draft": bot.source_draft,
        "history": bot.source_history,
        "widget_enabled": bot.widget_enabled,
        "widget_last_seen_at": bot.widget_last_seen_at,
        "whatsapp_enabled": bool(bot.whatsapp_phone_id and bot.hosted_link_enabled),
        "hosted_slug": bot.hosted_slug,
        "enabled": bot.is_enabled and bot.hosted_link_enabled,
        "paused": pause_reason is not None,
        "pause_reason": pause_reason,
        "revision": bot.publication_revision,
        "can_publish": publisher_eligible(owner) and not activation_pending(owner),
        "activation_pending": activation_pending(owner),
    }


@owner_router.get("")
async def read_settings(db: Database, owner: Owner):
    return await owner_profile(db, owner, await owner_bot(db, owner))


@owner_router.put("")
async def save_settings(data: BotSettings, db: Database, owner: Owner):
    bot = await owner_bot(db, owner, lock=True)
    if bot.publication_revision != data.revision:
        raise AppException("Settings changed. Reload this page and try again.", 409)
    current_ids = set(await ready_sources(db, bot))
    new_ids = set(data.source_ids)
    if current_ids != new_ids and (bot.widget_enabled or bot.hosted_link_enabled):
        raise AppException("Use a tested draft to change live sources.", 409)
    if new_ids - current_ids and not data.confirm_public:
        raise AppException(
            "Confirm that visitors may see excerpts from the selected files.", 422
        )
    verified_ids = set(
        await db.scalars(
            select(Document.id)
            .where(
                Document.id.in_(new_ids),
                Document.user_id == owner.id,
                Document.status == DocumentStatus.READY,
            )
            .with_for_update(read=True)
        )
    )
    if new_ids != verified_ids:
        raise AppException("Select only ready documents from your workspace.", 422)
    for field in ("display_name", "greeting", "fallback_message"):
        setattr(bot, field, getattr(data, field) or None)
    appearance = data.model_dump(
        include={"subtitle", "hosted_accent"}, exclude_none=True
    )
    if appearance:
        bot.colors = {**bot.colors, **appearance}
    if current_ids != new_ids:
        await db.execute(delete(BotSource).where(BotSource.bot_id == bot.id))
        db.add_all(
            BotSource(bot_id=bot.id, user_id=owner.id, document_id=source_id)
            for source_id in new_ids
        )
    if not new_ids:
        bot.hosted_link_enabled = False
        bot.widget_enabled = False
    bot.publication_revision = uuid.uuid4()
    await db.flush()
    result = await owner_profile(db, owner, bot)
    await db.commit()
    return result


@owner_router.put("/hosted-link")
async def set_hosted_link(data: PublishRequest, db: Database, owner: Owner):
    if data.enabled:
        await require_publishing(db)
        await verify_publisher(owner)
    bot = await owner_bot(db, owner, lock=True)
    if data.enabled and not await ready_sources(db, bot):
        raise AppException("Select at least one ready document before publishing.", 422)
    if data.enabled != bot.hosted_link_enabled:
        bot.hosted_link_enabled = data.enabled
        if data.enabled:
            if bot.hosted_slug is None:
                bot.hosted_slug = secrets.token_urlsafe(32)
            bot.is_enabled = True
        else:
            bot.hosted_session_revision = uuid.uuid4()
    await db.flush()
    result = await owner_profile(db, owner, bot)
    await db.commit()
    return result


@owner_router.post("/hosted-link/reset")
async def reset_hosted_link(data: HostedLink, db: Database, owner: Owner):
    bot = await owner_bot(db, owner, lock=True)
    if bot.hosted_slug != data.slug:
        raise AppException(
            "The link has changed. Reload settings before resetting it.", 409
        )
    bot.hosted_slug = secrets.token_urlsafe(32)
    await db.flush()
    result = await owner_profile(db, owner, bot)
    await db.commit()
    return result


class DraftVersion(BaseModel):
    revision: uuid.UUID
    draft_id: uuid.UUID | None = None


class DraftSelection(DraftVersion):
    source_ids: list[uuid.UUID] = Field(min_length=1, max_length=100)


class PreviewRequest(BaseModel):
    draft_id: uuid.UUID | None = None


class PreviewQuestion(Question):
    draft_id: uuid.UUID | None = None


async def source_snapshot(db, owner, ids, lock=True):
    query = (
        select(Document.id, Document.updated_at)
        .where(
            Document.user_id == owner.id,
            Document.id.in_(ids),
            Document.status == DocumentStatus.READY,
        )
        .order_by(Document.id)
    )
    if lock:
        query = query.with_for_update(read=True)
    rows = (await db.execute(query)).all()
    if not rows or len(rows) != len(set(ids)):
        raise AppException(
            "A selected source is missing or not ready. Review the selection.", 409
        )
    return {str(key): stamp.isoformat() for key, stamp in rows}


def check_version(bot, data):
    current = (bot.source_draft or {}).get("id")
    if bot.publication_revision != data.revision or current != (
        str(data.draft_id) if data.draft_id else None
    ):
        raise AppException(
            "The selection changed in another session. Reload before continuing.", 409
        )


async def checked_draft(db, bot, owner, draft_id, lock=True):
    draft = bot.source_draft
    if (
        not draft
        or draft["id"] != str(draft_id)
        or draft["base"] != str(bot.publication_revision)
    ):
        raise AppException(
            "The draft changed. Save a new selection and test it again.", 409
        )
    ids = [uuid.UUID(value) for value in draft["sources"]]
    if await source_snapshot(db, owner, ids, lock) != draft["sources"]:
        raise AppException(
            "Source contents changed. Save and test the draft again.", 409
        )
    return ids


@owner_router.put("/draft")
async def save_draft(data: DraftSelection, db: Database, owner: Owner):
    bot = await owner_bot(db, owner, lock=True)
    check_version(bot, data)
    bot.source_draft = {
        "id": str(uuid.uuid4()),
        "base": str(data.revision),
        "tested": False,
        "sources": await source_snapshot(db, owner, data.source_ids),
    }
    await db.flush()
    result = await owner_profile(db, owner, bot)
    await db.commit()
    return result


@owner_router.post("/draft/discard")
async def discard_draft(data: DraftVersion, db: Database, owner: Owner):
    bot = await owner_bot(db, owner, lock=True)
    check_version(bot, data)
    bot.source_draft = None
    await db.flush()
    result = await owner_profile(db, owner, bot)
    await db.commit()
    return result


async def archive_sources(db, bot, owner):
    previous = await ready_sources(db, bot)
    if previous:
        snapshot = {
            "id": str(bot.publication_revision),
            "replaced_at": datetime.now(UTC).isoformat(),
            "sources": await source_snapshot(db, owner, previous),
        }
        bot.source_history = [snapshot, *bot.source_history][:10]
    await db.execute(delete(BotSource).where(BotSource.bot_id == bot.id))


class PauseSources(DraftVersion):
    confirm_pause: bool


@owner_router.post("/draft/pause")
async def pause_sources(data: PauseSources, db: Database, owner: Owner):
    if not data.confirm_pause:
        raise AppException("Confirm that all visitor channels will pause.", 422)
    bot = await owner_bot(db, owner, lock=True)
    check_version(bot, data)
    await archive_sources(db, bot, owner)
    bot.hosted_link_enabled = False
    bot.widget_enabled = False
    bot.source_draft = None
    bot.publication_revision = uuid.uuid4()
    await db.execute(
        update(BusinessProfile)
        .where(BusinessProfile.user_id == owner.id)
        .values(tested_revision=None)
    )
    await db.flush()
    result = await owner_profile(db, owner, bot)
    await db.commit()
    return result


@owner_router.post("/draft/apply")
async def apply_draft(data: DraftVersion, db: Database, owner: Owner):
    bot = await owner_bot(db, owner, lock=True)
    check_version(bot, data)
    ids = await checked_draft(db, bot, owner, data.draft_id)
    if not bot.source_draft["tested"]:
        raise AppException("Get a supported answer in the draft preview first.", 422)
    if bot.widget_enabled or bot.hosted_link_enabled:
        await verify_publisher(owner)
    await archive_sources(db, bot, owner)
    db.add_all(
        BotSource(bot_id=bot.id, user_id=owner.id, document_id=key) for key in ids
    )
    bot.source_draft = None
    bot.publication_revision = uuid.uuid4()
    await db.execute(
        update(BusinessProfile)
        .where(BusinessProfile.user_id == owner.id)
        .values(tested_revision=bot.publication_revision)
    )
    await db.flush()
    result = await owner_profile(db, owner, bot)
    await db.commit()
    return result


async def preview_target(
    db: AsyncSession, owner: User, draft_id: uuid.UUID | None = None
) -> HostedTarget:
    bot = await owner_bot(db, owner)
    sources = (
        await checked_draft(db, bot, owner, draft_id, lock=False)
        if draft_id
        else await ready_sources(db, bot)
    )
    if not sources:
        raise AppException("Select a ready document to preview your chatbot.", 422)
    return HostedTarget(
        bot, owner, tuple(sources), True, owner.email, draft_id=draft_id
    )


@owner_router.post("/preview")
async def start_preview(db: Database, owner: Owner, data: PreviewRequest | None = None):
    target = await preview_target(db, owner, data.draft_id if data else None)
    return {
        **public_profile(target.bot, target.owner),
        "session": await open_session(target),
    }


@owner_router.post("/preview/chat")
async def preview_chat(
    data: PreviewQuestion, request: Request, db: Database, owner: Owner
):
    target = await preview_target(db, owner, data.draft_id)
    return await chat_response(request, data, db, target)


@router.post("/resolve")
async def resolve_link(data: HostedLink, request: Request, db: Database):
    ip = request.client.host if request.client else "unknown"
    await rate_limit("folio:hosted:resolve", ip, 60, 60)
    target = await public_target(db, data.slug)
    return {
        "slots": await availability(db, target),
        **public_profile(target.bot, target.owner),
        "session": await open_session(target),
    }


@router.post("/chat")
async def hosted_chat(data: VisitorQuestionRequest, request: Request, db: Database):
    ip = request.client.host if request.client else "unknown"
    await rate_limit("folio:hosted:chat", ip, 24, 60)
    await rate_limit("folio:hosted:bot-ip", f"{data.slug}:{ip}", 12, 60)
    target = await public_target(db, data.slug)
    return await chat_response(request, data, db, target)


async def chat_response(
    request: Request, data: Question, db: AsyncSession, target: HostedTarget
):
    events = reply_events(data, db, target)
    accepts_stream = any(
        media_type.split(";", 1)[0].strip().lower() == "text/event-stream"
        for media_type in request.headers.get("accept", "").split(",")
    )
    if not accepts_stream:
        async with aclosing(events):
            async for event in events:
                if event["type"] == "reply":
                    return event["reply"]

    async def event_stream():
        try:
            async with aclosing(events):
                async for event in events:
                    yield encode_event(event)
        except AppException as exc:
            report_error(target.surface, exc)
            yield encode_event(
                {"type": "error", "message": exc.message, "error_code": exc.error_code}
            )
        except Exception as exc:
            report_error(target.surface, exc)
            # Keep request content and provider diagnostics out of visitor responses.
            yield encode_event(
                {
                    "type": "error",
                    "message": "The answer could not be completed. Please try again.",
                }
            )

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


def social_reply(message: str) -> str | None:
    """Only standalone courtesies bypass retrieval. Keep mixed questions intact."""
    text = message.casefold().strip(" \t\r\n!.,?")
    if re.fullmatch(
        r"(?:hi+|hey+|hello+|howdy)(?: there)?|good (?:morning|afternoon|evening)", text
    ):
        return "Hey! What would you like to know?"
    if text in {"thanks", "thank you", "thanks a lot", "thank you so much"}:
        return "You're welcome!"
    return None


async def reply_events(data: Question, db: AsyncSession, target: HostedTarget):
    key = target.session_key(data.session)
    await rate_limit("folio:hosted:turns", key, 6, 60)
    owner = target.owner
    _, limits = account_plan(owner)
    reservation = None
    completed = False
    recorded_question = None
    try:
        async with session_history(key) as history:
            if not target.preview:
                await rate_limit(
                    "folio:hosted:bot-hour",
                    str(target.bot.id),
                    settings.HOSTED_BOT_HOURLY_LIMIT,
                    3600,
                )
            # Keep session and abuse checks, but don't bill, log or mark a draft
            # tested for a courtesy that never consults the business's sources.
            if greeting := social_reply(data.message):
                yield {
                    "type": "reply",
                    "reply": {
                        "question_id": None,
                        "answer": greeting,
                        "answered": True,
                        "sources": [],
                    },
                }
                return
            if owner.billing_enabled:
                await db.commit()
            reservation = (
                await reserve_period_question(owner.id)
                if owner.billing_enabled
                else await reserve_daily_usage(
                    owner.id, owner.time_zone, "messages", limits.messages_per_day
                )
            )
            yield {"type": "progress", "stage": "searching"}
            with ai_usage_context(target.surface, owner.id, owner.time_zone):
                async with asyncio.timeout(70):
                    question = data.message
                    chunks = []
                    if not (
                        contains_contact_details(question)
                        or asks_for_model_instructions(question)
                    ):
                        previous = next(
                            (
                                message["content"]
                                for message in reversed(history)
                                if message["role"] == "user"
                            ),
                            "",
                        )
                        query = (
                            f"{question}\n{previous}"[:750] if previous else question
                        )
                        scope = (
                            PrivateDocumentScope(owner.id, target.sources)
                            if target.draft_id
                            else PublishedBotScope(owner.id, target.bot.id)
                        )
                        chunks = await rank_chunks(db, query, scope)
                    if chunks:
                        yield {"type": "progress", "stage": "writing"}
                    answer = await answer_hosted(
                        question,
                        chunks,
                        history,
                        public_profile(target.bot)["fallback_message"],
                    )
            if target.preview:
                current = await preview_target(db, owner, target.draft_id)
            elif target.widget_origin:
                current = await public_target(
                    db,
                    target.bot.public_id,
                    verify=False,
                    widget_origin=target.widget_origin,
                )
            else:
                current = await public_target(db, target.bot.hosted_slug, verify=False)
            if target.whatsapp:
                current = replace(current, whatsapp=True)
            if current.session_key(data.session) != key:
                raise session_expired()
            if answer.status == "answered":
                history.extend(
                    [
                        {"role": "user", "content": question},
                        {"role": "assistant", "content": answer.text},
                    ]
                )
        if target.draft_id and answer.status == "answered":
            locked = await owner_bot(db, owner, lock=True)
            await checked_draft(db, locked, owner, target.draft_id)
            locked.source_draft = {**locked.source_draft, "tested": True}
        elif target.preview and answer.status == "answered":
            await db.execute(
                update(BusinessProfile)
                .where(BusinessProfile.user_id == owner.id)
                .values(tested_revision=target.bot.publication_revision)
            )
        # Without a model check, an unsupported question may contain sensitive text.
        if not target.preview and (chunks or answer.status == "sensitive"):
            recorded_question = VisitorQuestion(
                bot_id=target.bot.id,
                question=PRIVATE_QUESTION if answer.status == "sensitive" else question,
                answered=answer.status == "answered",
                session_hash=hashlib.sha256(data.session.encode()).hexdigest(),
                source_document_ids=list(
                    dict.fromkeys(
                        chunks[number - 1].document_id for number in answer.sources
                    )
                ),
            )
            db.add(recorded_question)
        await db.commit()
        completed = True
        reply = {
            "question_id": str(recorded_question.id) if recorded_question else None,
            "answer": answer.text,
            "answered": answer.status == "answered",
            "sources": [],
        }
        if target.preview:
            reply["sources"] = [
                {
                    "number": position,
                    "name": chunks[number - 1].metadata.get(
                        "original_name", "Published document"
                    ),
                    "page": chunks[number - 1].metadata.get("page_number"),
                    "excerpt": "\n\n".join(
                        quote for source, quote in answer.quotes if source == number
                    )
                    or chunks[number - 1].content[:1200],
                }
                for position, number in enumerate(answer.sources, 1)
            ]
            numbering = {old: new for new, old in enumerate(answer.sources, 1)}
            reply["answer"] = re.sub(
                r"\[Source (\d+)\]",
                lambda match: f"[Source {numbering[int(match[1])]}]",
                answer.text,
            )
        elif answer.status == "answered":
            reply["answer"] = re.sub(
                r"[ \t]*\[Source [0-9]{1,2}\]", "", answer.text
            ).strip()
    except AppException:
        raise
    except Exception:
        # Provider and database errors may include visitor text in their diagnostics.
        raise AppException(
            "The answer could not be completed. Please try again.", 503
        ) from None
    finally:
        if reservation is not None:
            await finish_message(
                reservation,
                completed=completed,
                email=target.alert_email,
                limit=limits.messages_per_day,
                time_zone=owner.time_zone,
            )
    yield {"type": "reply", "reply": reply}


@owner_router.get("/questions")
async def list_questions(
    db: Database,
    owner: Owner,
    offset: Annotated[int, Query(ge=0)] = 0,
    q: str = "",
    status: str = "all",
    days: Annotated[int, Query(ge=1, le=7)] = 7,
):
    bot = await owner_bot(db, owner)
    rows = (
        await db.scalars(
            select(VisitorQuestion)
            .where(
                VisitorQuestion.bot_id == bot.id,
                VisitorQuestion.created_at
                >= max(inbox_cutoff(), datetime.now(UTC) - timedelta(days=days)),
                VisitorQuestion.question.icontains(q.strip(), autoescape=True),
                {
                    "pending": VisitorQuestion.needs_follow_up,
                    "unanswered": ~VisitorQuestion.answered,
                    "answered": VisitorQuestion.answered,
                    "negative": VisitorQuestion.feedback_helpful.is_(False),
                }.get(status, True),
            )
            .order_by(VisitorQuestion.created_at.desc(), VisitorQuestion.id.desc())
            .offset(offset)
            .limit(21)
        )
    ).all()
    return {
        "questions": [
            {
                "id": row.id,
                "question": row.question,
                "answered": row.answered,
                "created_at": row.created_at,
                "needs_follow_up": row.needs_follow_up,
                "feedback_helpful": row.feedback_helpful,
            }
            for row in rows[:20]
        ],
        "next_offset": offset + 20 if len(rows) == 21 else None,
    }


@owner_router.get("/questions/{question_id}/sources")
async def question_sources(
    question_id: uuid.UUID, db: Database, owner: Owner, response: Response
):
    bot = await owner_bot(db, owner)
    question = await db.scalar(
        select(VisitorQuestion).where(
            VisitorQuestion.id == question_id,
            VisitorQuestion.bot_id == bot.id,
            VisitorQuestion.created_at >= inbox_cutoff(),
        )
    )
    if question is None:
        raise AppException("Visitor question not found.", 404)
    response.headers["Cache-Control"] = "private, no-store"
    document_ids = question.source_document_ids or []
    if not document_ids:
        return {"sources": []}
    documents = dict(
        (
            await db.execute(
                select(Document.id, Document.original_name).where(
                    Document.id.in_(document_ids),
                    Document.user_id == owner.id,
                )
            )
        )
        .tuples()
        .all()
    )
    return {
        "sources": [
            documents[identifier]
            for identifier in document_ids
            if identifier in documents
        ]
    }


@owner_router.delete("/questions/{question_id}", status_code=204)
async def remove_question(question_id: uuid.UUID, db: Database, owner: Owner):
    bot = await owner_bot(db, owner)
    await db.execute(
        delete(VisitorQuestion).where(
            VisitorQuestion.bot_id == bot.id, VisitorQuestion.id == question_id
        )
    )
    await db.commit()


@admin_router.get("")
async def get_public_bot_control(db: Database, _admin: Admin) -> AdminState:
    return AdminState(paused=await public_bots_paused(db))


@admin_router.put("")
async def set_public_bot_control(
    data: AdminState, db: Database, admin: Admin
) -> AdminState:
    control = await db.get(PublicBotControl, 1, with_for_update=True)
    if control is None:
        raise AppException("Public chatbot settings are unavailable.", 503)
    if control.paused != data.paused:
        control.paused = data.paused
        db.add(PublicBotAudit(actor_id=admin.id, paused=data.paused))
    await db.commit()
    return data
