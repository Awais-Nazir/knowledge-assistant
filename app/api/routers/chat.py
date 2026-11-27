import asyncio
import logging
import uuid
from contextlib import aclosing

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask

from app.api.deps import get_current_active_user
from app.core.config import settings
from app.core.database import get_db
from app.core.plans import account_plan
from app.core.sse import encode_event
from app.models.user import User
from app.schemas.chat import (
    ChatRequest,
    RenameSessionRequest,
    SessionDetailResponse,
    SessionListResponse,
    SessionResponse,
)
from app.services.ai_usage import ai_usage_context
from app.services.chat_service import chat_service
from app.services.usage_quota import reserve_daily_usage
from app.workers.usage_tasks import send_usage_alert

router = APIRouter(prefix="/chat", tags=["chat"])


@router.post("")
async def chat(
    data: ChatRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    _, limits = account_plan(current_user)
    reservation = await reserve_daily_usage(
        current_user.id, current_user.time_zone, "messages", limits.messages_per_day
    )
    try:
        with ai_usage_context("private_chat", current_user.id, current_user.time_zone):
            stream = await chat_service.chat(db, current_user, data)
    except BaseException:
        await asyncio.shield(reservation.settle(refund=True))
        raise

    completed = False

    async def settle() -> None:
        count = await asyncio.shield(reservation.settle(refund=not completed))
        if (
            settings.SMTP_HOST
            and settings.SMTP_FROM
            and count
            in {
                limits.messages_per_day * 4 // 5,
                limits.messages_per_day,
            }
        ):
            try:
                await asyncio.to_thread(
                    send_usage_alert.delay,
                    current_user.email,
                    count,
                    limits.messages_per_day,
                    reservation.reset_at,
                    current_user.time_zone,
                )
            except Exception:
                logging.getLogger(__name__).warning("Could not queue a quota email")

    async def event_stream():
        nonlocal completed
        try:
            with ai_usage_context(
                "private_chat", current_user.id, current_user.time_zone
            ):
                async with aclosing(stream):
                    async for event in stream:
                        yield encode_event(event)
            completed = True
            yield 'data: {"type":"done"}\n\n'
        except Exception:
            logging.getLogger(__name__).exception("Chat stream failed")
            yield (
                'data: {"type":"error","message":'
                '"The answer could not be completed. Please try again."}\n\n'
            )
        finally:
            await settle()

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        background=BackgroundTask(settle),
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/sessions", response_model=SessionListResponse)
async def list_sessions(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    return await chat_service.list_sessions(db, current_user, page, page_size)


@router.get(
    "/sessions/{session_id}",
    response_model=SessionDetailResponse,
)
async def get_session(
    session_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    return await chat_service.get_session_detail(db, current_user, session_id)


@router.patch("/sessions/{session_id}", response_model=SessionResponse)
async def rename_session(
    session_id: uuid.UUID,
    data: RenameSessionRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    return await chat_service.rename_session(db, current_user, session_id, data.title)


@router.delete("/sessions/{session_id}", status_code=204)
async def delete_session(
    session_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    await chat_service.delete_session(db, current_user, session_id)
