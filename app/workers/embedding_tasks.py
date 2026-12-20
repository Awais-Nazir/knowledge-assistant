from app.workers.celery_app import celery_app


@celery_app.task(bind=True, max_retries=3)
def process_document(self, document_id: str):
    import asyncio

    async def _process():
        import uuid
        from contextlib import AsyncExitStack

        from sqlalchemy import text
        from sqlalchemy.ext.asyncio import (
            async_sessionmaker,
            create_async_engine,
        )

        from app.core.config import settings
        from app.models.document import DocumentStatus
        from app.models.user import User
        from app.rag.chunker import extract_sections, semantic_chunk
        from app.rag.factory import create_embedder
        from app.repositories.chunk_repo import chunk_repo
        from app.repositories.document_repo import document_repo
        from app.services.ai_usage import ai_usage_context
        from app.storage.local import get_storage

        engine = create_async_engine(settings.DATABASE_URL)
        SessionLocal = async_sessionmaker(bind=engine, expire_on_commit=False)

        async with AsyncExitStack() as stack:
            stack.push_async_callback(engine.dispose)
            # The status transaction commits before embedding so the dashboard sees
            # progress. Hold a separate transaction lock across those commits.
            lock = await stack.enter_async_context(engine.begin())
            acquired = await lock.scalar(
                text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"folio:ingest:{uuid.UUID(document_id)}"},
            )
            if not acquired:
                return
            db = await stack.enter_async_context(SessionLocal())
            document = await document_repo.get_by_id(db, uuid.UUID(document_id))
            if not document or document.status in (
                DocumentStatus.READY,
                DocumentStatus.FAILED,
            ):
                return
            if document.status == DocumentStatus.PROCESSING:
                # The prior worker lost its lock after committing the marker.
                # Its provider request may already have been billed.
                await document_repo.update_status(
                    db,
                    document,
                    DocumentStatus.FAILED,
                    error_message=(
                        "Processing stopped. Remove the file and upload it again."
                    ),
                )
                await db.commit()
                return

            embedding_started = False
            try:
                # load file from storage
                storage = get_storage()
                file_path = await storage.get_url(document.storage_path)
                with open(file_path, "rb") as f:
                    file_bytes = f.read()

                if document.ocr_requested:
                    from app.services.ocr import extract_ocr_sections

                    sections = await asyncio.to_thread(extract_ocr_sections, file_bytes)
                else:
                    sections = extract_sections(
                        file_bytes,
                        document.mime_type,
                        document.page_count or settings.MAX_PDF_PAGES,
                    )
                if (
                    document.page_count is None
                    and document.mime_type == "application/pdf"
                ):
                    document.page_count = len(sections)
                page_chunks = [
                    (page, chunk)
                    for page, text in sections
                    for chunk in semantic_chunk(text)
                ]
                if not page_chunks:
                    raise ValueError(
                        "No searchable text found. "
                        "Scanned PDFs require OCR before upload."
                    )
                if len(page_chunks) > settings.MAX_DOCUMENT_CHUNKS:
                    raise ValueError(
                        "Document contains too much text. Split it into smaller files."
                    )
                chunks = [chunk for _, chunk in page_chunks]

                # embed chunks
                embedder = create_embedder()
                stack.push_async_callback(embedder.aclose)
                vectors = []
                owner = await db.get(User, document.user_id)
                if owner is None:
                    return
                await document_repo.update_status(
                    db, document, DocumentStatus.PROCESSING
                )
                await db.commit()
                with ai_usage_context(
                    "document_ingestion",
                    owner.id,
                    owner.time_zone,
                    sessions=SessionLocal,
                ):
                    for offset in range(0, len(chunks), 64):
                        embedding_started = True
                        vectors.extend(
                            await embedder.embed(chunks[offset : offset + 64])
                        )
                if len(vectors) != len(chunks):
                    raise ValueError("Embedding provider returned an incomplete result")
                from sqlalchemy import delete

                from app.models.chunk import DocumentChunk

                await db.execute(
                    delete(DocumentChunk).where(
                        DocumentChunk.document_id == document.id
                    )
                )

                # store chunks in database
                for i, (chunk_text, vector) in enumerate(zip(chunks, vectors)):
                    await chunk_repo.create(
                        db,
                        document_id=document.id,
                        user_id=document.user_id,
                        chunk_index=i,
                        content=chunk_text,
                        embedding=vector,
                        metadata_={
                            "original_name": document.original_name,
                            "source_kind": document.source_kind,
                            "source_url": document.source_url,
                            "ocr": document.ocr_requested,
                            "chunk_index": i,
                            "page_number": page_chunks[i][0],
                        },
                    )

                await document_repo.update_status(
                    db,
                    document,
                    DocumentStatus.READY,
                    chunk_count=len(chunks),
                )
                await db.commit()

            except Exception as exc:
                await db.rollback()
                if (
                    not embedding_started
                    and not isinstance(exc, ValueError)
                    and self.request.retries < self.max_retries
                ):
                    # Keep the page reservation through transient worker retries.
                    raise self.retry(exc=exc, countdown=60)
                document = await document_repo.get_by_id(db, uuid.UUID(document_id))
                if not document:
                    return
                await document_repo.update_status(
                    db,
                    document,
                    DocumentStatus.FAILED,
                    error_message=(
                        "Document processing failed. Remove the file and try again."
                    ),
                )
                await db.commit()
                raise

    asyncio.run(_process())
