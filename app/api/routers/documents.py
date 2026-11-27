import uuid

from fastapi import APIRouter, Depends, File, Query, UploadFile, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user
from app.core.database import get_db
from app.models.user import User
from app.schemas.common import SuccessResponse
from app.schemas.document import DocumentListResponse, DocumentResponse
from app.services.document_service import document_service

router = APIRouter(prefix="/documents", tags=["documents"])


@router.post(
    "",
    response_model=DocumentResponse,
    status_code=status.HTTP_201_CREATED,
)
async def upload_document(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    return await document_service.upload(db, current_user, file)


@router.get(
    "",
    response_model=DocumentListResponse,
)
async def list_documents(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    return await document_service.list_documents(db, current_user, page, page_size)


@router.delete(
    "/{document_id}",
    response_model=SuccessResponse,
)
async def delete_document(
    document_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    await document_service.delete(db, current_user, document_id)
    return SuccessResponse(message="Document deleted successfully")


@router.get("/{document_id}/passages")
async def document_passages(
    document_id: uuid.UUID,
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    from sqlalchemy import select

    from app.core.exceptions import NotFoundError
    from app.models.chunk import DocumentChunk
    from app.repositories.document_repo import document_repo

    document = await document_repo.get_by_id_and_user(db, document_id, current_user.id)
    if not document:
        raise NotFoundError("Document", document_id)
    result = await db.execute(
        select(DocumentChunk)
        .where(
            DocumentChunk.document_id == document_id,
            DocumentChunk.user_id == current_user.id,
        )
        .order_by(DocumentChunk.chunk_index)
        .offset(offset)
        .limit(21)
    )
    chunks = list(result.scalars().all())
    return {
        "name": document.original_name,
        "passages": [
            {
                "id": str(c.id),
                "content": c.content,
                "page_number": c.metadata_.get("page_number"),
                "chunk_index": c.chunk_index,
            }
            for c in chunks[:20]
        ],
        "next_offset": offset + 20 if len(chunks) > 20 else None,
    }
