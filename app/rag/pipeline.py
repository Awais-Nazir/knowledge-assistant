from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession

from app.rag.factory import get_embedder, get_llm, get_reranker
from app.rag.hybrid_retriever import (
    PrivateDocumentScope,
    PublishedBotScope,
    RetrievedChunk,
    hybrid_retrieve,
)
from app.rag.prompt_builder import build_prompt


async def run_rag_pipeline(
    db: AsyncSession,
    query: str,
    *,
    scope: PrivateDocumentScope | PublishedBotScope,
    memory_summary: str | None = None,
    recent_messages: list[dict] | None = None,
    citations: list[dict] | None = None,
) -> AsyncGenerator[str, None]:
    """
    Orchestrates the full RAG pipeline:
    1. Hybrid retrieval (dense + sparse)
    2. Reranking
    3. Prompt building
    4. Streaming LLM generation
    """

    # ── Stage 1: Hybrid retrieval ──────────────────────────
    candidates = await hybrid_retrieve(
        db=db,
        embedder=get_embedder(),
        query=query,
        scope=scope,
        top_k=20,
    )

    if not candidates:

        async def _empty():
            yield "I couldn't find any relevant information in your documents."

        return _empty()

    # ── Stage 2: Reranking ─────────────────────────────────
    reranked = await get_reranker().rerank(
        query=query,
        documents=[c.content for c in candidates],
        top_n=5,
    )

    # map reranked results back to full chunk objects
    top_chunks: list[RetrievedChunk] = [candidates[r.index] for r in reranked]

    if citations is not None:
        citations.extend(
            {
                "chunk_id": str(chunk.chunk_id),
                "document_id": str(chunk.document_id),
                "chunk_index": chunk.metadata.get("chunk_index"),
                "document_name": chunk.metadata.get("original_name", "Document"),
                "page_number": chunk.metadata.get("page_number"),
                "content_preview": chunk.content,
            }
            for chunk in top_chunks
        )

    # ── Stage 3: Prompt building ───────────────────────────
    system_prompt, user_prompt = build_prompt(
        query=query,
        chunks=top_chunks,
        memory_summary=memory_summary
        if isinstance(scope, PrivateDocumentScope)
        else None,
        recent_messages=recent_messages
        if isinstance(scope, PrivateDocumentScope)
        else None,
    )

    # ── Stage 4: Streaming generation ─────────────────────
    return get_llm().generate(
        prompt=user_prompt,
        system=system_prompt,
    )
