import io

from fastapi import APIRouter, Depends, UploadFile
from pydantic import BaseModel, Field, StrictBool, field_validator
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import Headers

from app.api.deps import get_current_active_user
from app.core.database import get_db
from app.core.rate_limit import rate_limit
from app.models.user import User
from app.schemas.document import DocumentResponse
from app.services.document_service import document_service
from app.services.website_import import fetch_page, preview_token, verify_preview

router = APIRouter(prefix="/knowledge/website", tags=["website knowledge"])


class PreviewRequest(BaseModel):
    url: str = Field(min_length=8, max_length=2048)


class ImportRequest(BaseModel):
    text: str = Field(min_length=20, max_length=20_000)
    preview_token: str = Field(max_length=4096)
    approved: StrictBool

    @field_validator("approved")
    @classmethod
    def require_approval(cls, value):
        if not value:
            raise ValueError("Review and approve the extracted text first.")
        return value


@router.post("/preview")
async def preview(
    data: PreviewRequest,
    owner: User = Depends(get_current_active_user),
):
    await rate_limit("folio:website:minute", str(owner.id), 3, 60)
    await rate_limit("folio:website:day", str(owner.id), 20, 86400)
    title, text = await fetch_page(data.url)
    return {
        "title": title,
        "text": text,
        "url": data.url,
        "preview_token": preview_token(owner.id, data.url, title, text),
    }


@router.post("", status_code=201, response_model=DocumentResponse)
async def import_preview(
    data: ImportRequest,
    db: AsyncSession = Depends(get_db),
    owner: User = Depends(get_current_active_user),
):
    state = verify_preview(owner.id, data.preview_token, data.text)
    file = UploadFile(
        io.BytesIO(data.text.encode()),
        filename=state["title"] + ".txt",
        headers=Headers({"content-type": "text/plain"}),
    )
    return await document_service.upload(
        db,
        owner,
        file,
        source_kind="website",
        source_url=state["url"],
    )
