import uuid
from datetime import datetime

from pydantic import BaseModel

from app.models.document import DocumentStatus


class DocumentResponse(BaseModel):
    id: uuid.UUID
    category: str | None = None
    filename: str
    original_name: str
    mime_type: str
    file_size: int
    status: DocumentStatus
    error_message: str | None
    source_kind: str = "file"
    source_url: str | None = None
    ocr_requested: bool = False
    question: str | None = None
    answer: str | None = None
    page_count: int | None = None
    chunk_count: int
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class DocumentListResponse(BaseModel):
    items: list[DocumentResponse]
    total: int
    page: int
    page_size: int
    has_next: bool
    has_previous: bool
