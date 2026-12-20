import re
from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.rag.factory import get_embedder, get_llm, get_reranker
from app.rag.grounding import asks_for_model_instructions, grounded_answer
from app.rag.hybrid_retriever import (
    PrivateDocumentScope,
    PublishedBotScope,
    RetrievedChunk,
    hybrid_retrieve,
)
from app.rag.prompt_builder import build_prompt


async def rank_chunks(
    db: AsyncSession,
    query: str,
    scope: PrivateDocumentScope | PublishedBotScope,
) -> list[RetrievedChunk]:
    candidates = await hybrid_retrieve(
        db=db, embedder=get_embedder(), query=query, scope=scope, top_k=20
    )
    if not candidates:
        return []
    minimum = settings.HOSTED_MIN_DENSE_SIMILARITY
    if (
        isinstance(scope, PublishedBotScope)
        and minimum is not None
        and all(
            not chunk.keyword_match
            and chunk.dense_similarity is not None
            and chunk.dense_similarity < minimum
            for chunk in candidates
        )
    ):
        return []
    reranked = await get_reranker().rerank(
        query=query, documents=[chunk.content for chunk in candidates], top_n=5
    )
    return [candidates[result.index] for result in reranked]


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

    fallback = "I couldn't find that information in your documents."

    async def answer_text(text: str):
        yield text

    if asks_for_model_instructions(query):
        return answer_text(fallback)
    top_chunks = await rank_chunks(db, query, scope)
    if not top_chunks:
        return answer_text(fallback)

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

    answer = await grounded_answer(
        get_llm(),
        system_prompt,
        user_prompt,
        [chunk.content for chunk in top_chunks],
        fallback,
    )
    if answer.status != "answered":
        return answer_text(fallback)
    numbering = {old: new for new, old in enumerate(answer.sources, 1)}
    text = re.sub(
        r"\[Source (\d+)\]",
        lambda match: f"[Source {numbering[int(match[1])]}]",
        answer.text,
    )
    if citations is not None:
        citations.extend(
            {
                "chunk_id": str(chunk.chunk_id),
                "document_id": str(chunk.document_id),
                "chunk_index": chunk.metadata.get("chunk_index"),
                "document_name": chunk.metadata.get("original_name", "Document"),
                "page_number": chunk.metadata.get("page_number"),
                "content_preview": "\n\n".join(
                    quote for source, quote in answer.quotes if source == number
                )
                or chunk.content,
            }
            for number in answer.sources
            for chunk in [top_chunks[number - 1]]
        )

    return answer_text(text)
