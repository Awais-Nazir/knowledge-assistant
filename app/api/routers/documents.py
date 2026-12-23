import uuid

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
    status,
)
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.api.deps import get_current_active_user
from app.core.database import get_db
from app.core.exceptions import AppException
from app.models.bot import Bot, BotSource
from app.models.document import Document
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
    ocr: bool = Form(default=False),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    return await document_service.upload(db, current_user, file, ocr_requested=ocr)


class UploadPermissionRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    size: int = Field(gt=0, le=10 * 1024 * 1024)
    ocr: bool = False


@router.post("/upload-permission")
async def upload_permission(
    data: UploadPermissionRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    from app.core.config import settings
    from app.services.owned_auth_crypto import AuthKeys
    from app.services.owned_uploads import OwnedUploads

    if settings.AUTH_PROVIDER != "owned":
        raise HTTPException(404)
    session = request.headers.get("authorization", "").removeprefix("Bearer ")
    permission = await OwnedUploads(AuthKeys.from_settings(settings)).issue(
        db, session, data.name, data.size, data.ocr
    )
    if permission is None:
        raise HTTPException(429, detail="Too many upload attempts")
    return {"upload_permission": permission}


@router.post("/upload-authorized", response_model=DocumentResponse, status_code=201)
async def upload_authorized(
    request: Request,
    file: UploadFile = File(...),
    ocr: bool = Form(False),
    db: AsyncSession = Depends(get_db),
):
    from app.core.config import settings
    from app.services.owned_auth_crypto import AuthKeys
    from app.services.owned_uploads import OwnedUploads

    if settings.AUTH_PROVIDER != "owned" or request.headers.get(
        "origin"
    ) != settings.FRONTEND_URL.rstrip("/"):
        raise HTTPException(403)
    permission = request.headers.get("authorization", "").removeprefix("FolioUpload ")
    owner = await OwnedUploads(AuthKeys.from_settings(settings)).consume(
        db, permission, file.filename, file.size, ocr
    )
    # Consume before extraction/queueing so failures never make a permission reusable.
    await db.commit()
    return await document_service.upload(db, owner, file, ocr_requested=ocr)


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


class CategoryUpdate(BaseModel):
    ids: list[uuid.UUID] = Field(min_length=1, max_length=100)
    category: str = Field(max_length=60)


@router.put("/category")
async def categorize(
    data: CategoryUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    rows = list(
        await db.scalars(
            select(Document)
            .where(Document.user_id == current_user.id, Document.id.in_(data.ids))
            .order_by(Document.id)
            .with_for_update()
        )
    )
    if len(rows) != len(set(data.ids)):
        raise AppException(
            "One or more sources are unavailable. Refresh your library.", 409
        )
    for row in rows:
        # Organization changes do not invalidate a tested content snapshot.
        row.category = data.category.strip() or None
        flag_modified(row, "updated_at")
    await db.commit()
    return {"updated": len(rows)}


@router.delete(
    "/{document_id}",
    response_model=SuccessResponse,
)
async def delete_document(
    document_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    bot = await db.scalar(
        select(Bot).where(Bot.user_id == current_user.id).with_for_update()
    )
    if bot and await db.scalar(
        select(BotSource.document_id).where(
            BotSource.bot_id == bot.id, BotSource.document_id == document_id
        )
    ):
        raise AppException(
            "Replace or deselect this source in Test & publish first.",
            409,
        )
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
