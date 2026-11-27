from app.workers.celery_app import celery_app


@celery_app.task(bind=True, max_retries=3)
def process_document(self, document_id: str):
    import asyncio

    async def _process():
        import uuid

        from sqlalchemy.ext.asyncio import (
            async_sessionmaker,
            create_async_engine,
        )

        from app.core.config import settings
        from app.models.document import DocumentStatus
        from app.rag.chunker import extract_sections, semantic_chunk
        from app.rag.factory import get_embedder
        from app.repositories.chunk_repo import chunk_repo
        from app.repositories.document_repo import document_repo
        from app.storage.local import get_storage

        engine = create_async_engine(settings.DATABASE_URL)
        SessionLocal = async_sessionmaker(bind=engine, expire_on_commit=False)

        async with SessionLocal() as db:
            document = await document_repo.get_by_id(db, uuid.UUID(document_id))
            if not document:
                return

            try:
                # mark as processing
                await document_repo.update_status(
                    db, document, DocumentStatus.PROCESSING
                )
                await db.commit()

                # load file from storage
                storage = get_storage()
                file_path = await storage.get_url(document.storage_path)
                with open(file_path, "rb") as f:
                    file_bytes = f.read()

                sections = extract_sections(
                    file_bytes, document.mime_type, settings.MAX_PDF_PAGES
                )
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
                embedder = get_embedder()
                vectors = []
                for offset in range(0, len(chunks), 64):
                    vectors.extend(await embedder.embed(chunks[offset : offset + 64]))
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
                await document_repo.update_status(
                    db,
                    document,
                    DocumentStatus.FAILED,
                    error_message=str(exc),
                )
                await db.commit()
                raise self.retry(exc=exc, countdown=60)

        await engine.dispose()

    asyncio.run(_process())
