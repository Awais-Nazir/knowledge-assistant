import uuid
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.rag.interfaces import BaseEmbedder


@dataclass
class RetrievedChunk:
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    content: str
    metadata: dict
    score: float


async def hybrid_retrieve(
    db: AsyncSession,
    embedder: BaseEmbedder,
    query: str,
    user_id: uuid.UUID,
    top_k: int = 20,
    document_ids: list[uuid.UUID] | None = None,
) -> list[RetrievedChunk]:
    """
    Combines dense vector search with sparse BM25 keyword search.
    Fuses results using Reciprocal Rank Fusion (RRF).
    """

    # ── 1. Dense retrieval — vector similarity search ──────
    query_vector = await embedder.embed_query(query)
    vector_str = f"[{','.join(str(x) for x in query_vector)}]"

    # PREVIOUSLY:
    #  vector::vector
    #  NOW:
    #  1 - (embedding <=> CAST(:vector AS vector)) as score

    scope = (
        " AND document_id = ANY(CAST(:document_ids AS uuid[]))" if document_ids else ""
    )
    params = {"user_id": str(user_id), "limit": top_k}
    if document_ids:
        params["document_ids"] = [str(value) for value in document_ids]

    dense_results = await db.execute(
        text(f"""
            SELECT id, document_id, content, metadata,
                    1 - (embedding <=> CAST(:vector AS vector)) as score
            FROM document_chunks
            WHERE user_id = :user_id
              AND embedding IS NOT NULL {scope}
            ORDER BY embedding <=> CAST(:vector AS vector)
            LIMIT :limit
        """),
        {
            "vector": vector_str,
            **params,
        },
    )
    dense_rows = dense_results.fetchall()

    # Bound sparse candidates in PostgreSQL; never load the entire library into Python.
    sparse_result = await db.execute(
        text(f"""
        SELECT id, document_id, content, metadata,
               ts_rank_cd(
                   to_tsvector('simple', content), plainto_tsquery('simple', :query)
               ) AS score
        FROM document_chunks
        WHERE user_id = :user_id AND embedding IS NOT NULL {scope}
          AND to_tsvector('simple', content) @@ plainto_tsquery('simple', :query)
        ORDER BY score DESC, id LIMIT :limit
    """),
        {**params, "query": query},
    )
    sparse_ranked = [
        RetrievedChunk(
            row.id, row.document_id, row.content, row.metadata or {}, float(row.score)
        )
        for row in sparse_result.fetchall()
    ]

    # ── 3. Reciprocal Rank Fusion ──────────────────────────
    dense_ranked = [
        RetrievedChunk(
            chunk_id=row.id,
            document_id=row.document_id,
            content=row.content,
            metadata=row.metadata or {},
            score=float(row.score),
        )
        for row in dense_rows
    ]

    return _rrf_fusion(dense_ranked, sparse_ranked, top_k=top_k)


def _rrf_fusion(
    dense: list[RetrievedChunk],
    sparse: list[RetrievedChunk],
    top_k: int,
    k: int = 60,
) -> list[RetrievedChunk]:
    """
    Reciprocal Rank Fusion — combines two ranked lists into one.

    RRF score = 1/(k + rank_in_list_1) + 1/(k + rank_in_list_2)

    k=60 is the standard constant that prevents high scores from
    dominating. A chunk ranked 1st in both lists scores highest.
    A chunk that only appears in one list gets partial credit.
    """
    scores: dict[uuid.UUID, float] = {}
    chunks: dict[uuid.UUID, RetrievedChunk] = {}

    for rank, chunk in enumerate(dense):
        scores[chunk.chunk_id] = scores.get(chunk.chunk_id, 0) + 1 / (k + rank + 1)
        chunks[chunk.chunk_id] = chunk

    for rank, chunk in enumerate(sparse):
        scores[chunk.chunk_id] = scores.get(chunk.chunk_id, 0) + 1 / (k + rank + 1)
        chunks[chunk.chunk_id] = chunk

    sorted_ids = sorted(scores.keys(), key=lambda x: scores[x], reverse=True)

    return [chunks[cid] for cid in sorted_ids[:top_k]]
