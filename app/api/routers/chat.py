import logging
import uuid

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user
from app.core.database import get_db
from app.core.sse import encode_event
from app.models.user import User
from app.schemas.chat import (
    ChatRequest,
    RenameSessionRequest,
    SessionDetailResponse,
    SessionListResponse,
    SessionResponse,
)
from app.services.chat_service import chat_service

router = APIRouter(prefix="/chat", tags=["chat"])


@router.post("")
async def chat(
    data: ChatRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    stream = await chat_service.chat(db, current_user, data)

    async def event_stream():
        try:
            async for event in stream:
                yield encode_event(event)
            yield 'data: {"type":"done"}\n\n'
        except Exception:
            logging.getLogger(__name__).exception("Chat stream failed")
            yield (
                'data: {"type":"error","message":'
                '"The answer could not be completed. Please try again."}\n\n'
            )

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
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
