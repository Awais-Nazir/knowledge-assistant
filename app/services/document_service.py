import asyncio
import logging
import uuid

from fastapi import UploadFile
from pypdf import PdfReader
from pypdf.errors import PdfReadError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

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
from app.rag.chunker import extract_sections
from app.repositories.document_repo import document_repo
from app.schemas.document import DocumentListResponse, DocumentResponse
from app.services.usage_quota import reserve_daily_usage
from app.storage.local import get_storage

PDF_MIME_TYPE = "application/pdf"
_pdf_scan_slot = asyncio.Semaphore(1)
logger = logging.getLogger(__name__)


def _validate_pdf(file_bytes: bytes, page_limit: int) -> int:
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
    if not any(content.strip() for _, content in sections):
        raise ValidationError(
            "Upload a PDF with selectable text. Scanned PDFs are unsupported."
        )
    return len(sections)


def _legacy_pdf_page_count(path: str, fallback: int) -> int:
    try:
        with open(path, "rb") as pdf:
            return len(PdfReader(pdf).pages)
    except Exception:
        return fallback


class DocumentService:
    async def stored_pdf_pages(self, db: AsyncSession, user: User) -> int:
        documents = await db.scalars(
            select(Document).where(
                Document.user_id == user.id,
                Document.mime_type == PDF_MIME_TYPE,
                Document.status != DocumentStatus.FAILED,
            )
        )
        _, limits = account_plan(user)
        total = 0
        for document in documents:
            if document.page_count is not None:
                total += document.page_count
            else:
                # Read pre-quota PDFs from storage. An unreadable legacy file
                # reserves the allowance until the owner removes it.
                path = await get_storage().get_url(document.storage_path)
                async with _pdf_scan_slot:
                    total += await asyncio.to_thread(
                        _legacy_pdf_page_count, path, limits.stored_pdf_pages
                    )
        return total

    async def upload(
        self,
        db: AsyncSession,
        user: User,
        file: UploadFile,
    ) -> DocumentResponse:
        _, limits = account_plan(user)
        if file.content_type != PDF_MIME_TYPE:
            raise UnsupportedFileTypeError(
                file_type=file.content_type,
                allowed_types=[PDF_MIME_TYPE],
            )

        max_bytes = limits.pdf_size_mb * 1024 * 1024
        file_bytes = await file.read(max_bytes + 1)
        if len(file_bytes) > max_bytes:
            raise FileTooLargeError(max_size_mb=limits.pdf_size_mb)

        async with _pdf_scan_slot:
            page_count = await asyncio.to_thread(
                _validate_pdf, file_bytes, limits.stored_pdf_pages
            )
        reservation = await reserve_daily_usage(
            user.id, user.time_zone, "uploads", limits.uploads_per_day
        )
        unique_name = f"{uuid.uuid4()}.pdf"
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
                    f"Your workspace can store {limits.stored_pdf_pages} PDF pages. "
                    "Remove a document before adding more pages."
                )
            try:
                await storage.save(file_bytes, storage_path)
                document = await document_repo.create(
                    db,
                    user_id=user.id,
                    filename=unique_name,
                    original_name=file.filename or unique_name,
                    mime_type=PDF_MIME_TYPE,
                    file_size=len(file_bytes),
                    page_count=page_count,
                    storage_path=storage_path,
                    status=DocumentStatus.PENDING,
                    chunk_count=0,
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
