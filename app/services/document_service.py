import asyncio
import logging
import shutil
import uuid
from pathlib import Path

from fastapi import UploadFile
from pypdf import PdfReader
from pypdf.errors import PdfReadError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import (
    AppException,
    AuthenticationError,
    FileTooLargeError,
    NotFoundError,
    UnsupportedFileTypeError,
    ValidationError,
)
from app.core.plans import account_plan
from app.models.document import Document, DocumentStatus
from app.models.user import User
from app.rag.chunker import (
    CHARACTERS_PER_PAGE,
    DOCUMENT_TYPES,
    PDF_MIME_TYPE,
    extract_sections,
)
from app.repositories.document_repo import document_repo
from app.schemas.document import DocumentListResponse, DocumentResponse
from app.services.usage_quota import reserve_daily_usage
from app.storage.local import get_storage

_document_scan_slot = asyncio.Semaphore(1)
logger = logging.getLogger(__name__)


def _validate_pdf(
    file_bytes: bytes, page_limit: int, allow_scanned: bool = False
) -> int:
    if not file_bytes.startswith(b"%PDF-"):
        raise ValidationError("Upload a valid PDF file.")
    try:
        sections = extract_sections(file_bytes, PDF_MIME_TYPE, page_limit)
    except ValueError as exc:
        if str(exc).startswith(("PDF exceeds the ", "Password-protected PDFs")):
            raise ValidationError(str(exc)) from None
        raise ValidationError("This PDF could not be read.") from None
    except (PdfReadError, OSError, TypeError, KeyError, RecursionError) as exc:
        raise ValidationError("This PDF could not be read.") from exc
    if not allow_scanned and not any(content.strip() for _, content in sections):
        raise ValidationError(
            "Upload a PDF with selectable text. Scanned PDFs are unsupported."
        )
    return len(sections)


def _legacy_page_count(path: str, mime_type: str, fallback: int) -> int:
    try:
        if mime_type == PDF_MIME_TYPE:
            with open(path, "rb") as pdf:
                return len(PdfReader(pdf).pages)
        return _document_pages(Path(path).read_bytes(), mime_type, fallback)
    except Exception:
        return fallback


def _document_pages(
    content: bytes, mime_type: str, page_limit: int, allow_scanned: bool = False
) -> int:
    if mime_type == PDF_MIME_TYPE:
        return _validate_pdf(content, page_limit, allow_scanned)
    try:
        sections = extract_sections(content, mime_type)
    except ValueError as exc:
        raise ValidationError(str(exc)) from None
    if not any(text.strip() for _, text in sections):
        raise ValidationError("This document has no readable text.")
    size = sum(len(text) for _, text in sections)
    return (size + CHARACTERS_PER_PAGE - 1) // CHARACTERS_PER_PAGE


class DocumentService:
    async def stored_pdf_pages(self, db: AsyncSession, user: User) -> int:
        documents = await db.scalars(
            select(Document).where(
                Document.user_id == user.id,
                Document.mime_type.in_(DOCUMENT_TYPES.values()),
                Document.status != DocumentStatus.FAILED,
            )
        )
        _, limits = account_plan(user)
        total = 0
        for document in documents:
            if document.page_count is not None:
                total += document.page_count
            else:
                # Read pre-quota files from storage. An unreadable legacy file
                # reserves the allowance until the owner removes it.
                path = await get_storage().get_url(document.storage_path)
                async with _document_scan_slot:
                    total += await asyncio.to_thread(
                        _legacy_page_count,
                        path,
                        document.mime_type,
                        limits.stored_pdf_pages,
                    )
        return total

    async def upload(
        self,
        db: AsyncSession,
        user: User,
        file: UploadFile,
        *,
        source_kind: str = "file",
        source_url: str | None = None,
        ocr_requested: bool = False,
        question: str | None = None,
        answer: str | None = None,
    ) -> DocumentResponse:
        _, limits = account_plan(user)
        suffix = Path(file.filename or "").suffix.lower()
        reported = (file.content_type or "").split(";", 1)[0].strip().lower()
        if not suffix and reported == PDF_MIME_TYPE:
            suffix = ".pdf"
        mime_type = DOCUMENT_TYPES.get(suffix)
        accepted_mime = {"", "application/octet-stream", mime_type}
        if suffix == ".docx":
            accepted_mime.update(("application/zip", "application/x-zip-compressed"))
        if mime_type is None or reported not in accepted_mime:
            raise UnsupportedFileTypeError(
                file_type=suffix or reported,
                allowed_types=list(DOCUMENT_TYPES),
            )

        if ocr_requested:
            if mime_type != PDF_MIME_TYPE:
                raise ValidationError("Text recognition is available for PDFs only.")
            if not settings.ENABLE_OCR or not shutil.which("tesseract"):
                raise ValidationError(
                    "Text recognition is unavailable in this deployment."
                )

        max_bytes = limits.pdf_size_mb * 1024 * 1024
        file_bytes = await file.read(max_bytes + 1)
        if len(file_bytes) > max_bytes:
            raise FileTooLargeError(max_size_mb=limits.pdf_size_mb)

        async with _document_scan_slot:
            page_count = await asyncio.to_thread(
                _document_pages,
                file_bytes,
                mime_type,
                min(limits.ocr_pages, limits.stored_pdf_pages, settings.OCR_MAX_PAGES)
                if ocr_requested
                else limits.stored_pdf_pages,
                ocr_requested,
            )
        reservation = await reserve_daily_usage(
            user.id,
            user.time_zone,
            "uploads" if source_kind in ("file", "website") else "knowledge_edits",
            limits.uploads_per_day if source_kind in ("file", "website") else 20,
        )
        unique_name = f"{uuid.uuid4()}{suffix}"
        storage_path = f"users/{user.id}/documents/{unique_name}"
        from app.workers.embedding_tasks import process_document

        retained = False
        try:
            storage = get_storage()
            # Serialize the page check and document creation for this account.
            active = await db.scalar(
                select(User.is_active).where(User.id == user.id).with_for_update()
            )
            if not active:
                raise AuthenticationError("Account is unavailable")
            current_pages = await self.stored_pdf_pages(db, user)
            if current_pages + page_count > limits.stored_pdf_pages:
                raise ValidationError(
                    f"Your storage limit is {limits.stored_pdf_pages} document pages. "
                    "Remove a document before adding more pages."
                )
            try:
                await storage.save(file_bytes, storage_path)
                document = await document_repo.create(
                    db,
                    user_id=user.id,
                    filename=unique_name,
                    original_name=file.filename or unique_name,
                    mime_type=mime_type,
                    file_size=len(file_bytes),
                    page_count=page_count,
                    storage_path=storage_path,
                    status=DocumentStatus.PENDING,
                    chunk_count=0,
                    source_kind=source_kind,
                    source_url=source_url,
                    ocr_requested=ocr_requested,
                    question=question,
                    answer=answer,
                )
                await db.commit()
            except Exception:
                await db.rollback()
                await storage.delete(storage_path)
                raise

            retained = True
            try:
                await asyncio.to_thread(process_document.delay, str(document.id))
            except Exception:
                logger.exception("Could not queue document %s", document.id)
                pending = await db.scalar(
                    select(Document).where(Document.id == document.id).with_for_update()
                )
                if pending is not None and pending.status == DocumentStatus.PENDING:
                    pending.status = DocumentStatus.FAILED
                    pending.error_message = (
                        "Upload queue unavailable. Please upload again."
                    )
                    await db.commit()
                    retained = False
                    raise AppException(
                        pending.error_message, 503, "UPLOAD_QUEUE_UNAVAILABLE"
                    ) from None
            return DocumentResponse.model_validate(document)
        finally:
            await asyncio.shield(reservation.settle(refund=not retained))

    async def list_documents(
        self,
        db: AsyncSession,
        user: User,
        page: int = 1,
        page_size: int = 20,
    ) -> DocumentListResponse:
        documents, total = await document_repo.get_all_for_user(
            db, user.id, page, page_size
        )
        return DocumentListResponse(
            items=[DocumentResponse.model_validate(d) for d in documents],
            total=total,
            page=page,
            page_size=page_size,
            has_next=(page * page_size) < total,
            has_previous=page > 1,
        )

    async def delete(
        self,
        db: AsyncSession,
        user: User,
        document_id: uuid.UUID,
    ) -> None:
        document = await document_repo.get_by_id_and_user(db, document_id, user.id)
        if not document:
            raise NotFoundError("Document", document_id)

        # delete from storage
        storage = get_storage()
        await storage.delete(document.storage_path)

        # delete from database (cascades to chunks)
        await document_repo.delete(db, document)


document_service = DocumentService()
