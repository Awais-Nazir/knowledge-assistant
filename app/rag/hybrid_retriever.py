import uuid
from dataclasses import dataclass, replace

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
    dense_similarity: float | None = None
    keyword_match: bool = False


@dataclass(frozen=True, slots=True)
class PrivateDocumentScope:
    user_id: uuid.UUID
    document_ids: tuple[uuid.UUID, ...] | None = None


@dataclass(frozen=True, slots=True)
class PublishedBotScope:
    user_id: uuid.UUID
    bot_id: uuid.UUID


async def hybrid_retrieve(
    db: AsyncSession,
    embedder: BaseEmbedder,
    query: str,
    *,
    scope: PrivateDocumentScope | PublishedBotScope,
    top_k: int = 20,
) -> list[RetrievedChunk]:
    """Rank only ready documents in the explicitly selected retrieval scope."""
    params = {"user_id": str(scope.user_id), "limit": top_k}
    document_filter = "d.user_id = :user_id AND d.status = 'READY'"
    published = isinstance(scope, PublishedBotScope)
    if published:
        params["bot_id"] = str(scope.bot_id)
        document_filter += """
            AND EXISTS (
                SELECT 1 FROM bot_sources AS bs
                WHERE bs.bot_id = :bot_id AND bs.user_id = d.user_id
                  AND bs.document_id = d.id
            )
        """
        if not await db.scalar(
            text(
                f"SELECT EXISTS (SELECT 1 FROM documents AS d WHERE {document_filter})"
            ),
            params,
        ):
            return []
    elif scope.document_ids is not None:
        if not scope.document_ids:
            return []
        document_filter += " AND d.id = ANY(CAST(:document_ids AS uuid[]))"
        params["document_ids"] = [str(value) for value in scope.document_ids]

    eligible_chunks = """
        FROM document_chunks AS c
        JOIN documents AS d ON d.id = c.document_id AND d.user_id = c.user_id
    """
    embedded_chunks = (
        eligible_chunks + f" WHERE {document_filter} AND c.embedding IS NOT NULL"
    )
    if published:
        # Rank the bot's eligible vectors exactly. The global approximate index
        # can otherwise return too few rows after filtering for a small bot.
        dense_prefix = f"""
            WITH bot_chunks AS MATERIALIZED (
                SELECT c.id, c.document_id, c.content, c.metadata, c.embedding
                {embedded_chunks}
            )
        """
        dense_source = "FROM bot_chunks AS c"
    else:
        dense_prefix = ""
        dense_source = embedded_chunks

    query_vector = await embedder.embed_query(query)
    vector_str = f"[{','.join(str(x) for x in query_vector)}]"
    dense_results = await db.execute(
        text(f"""
            {dense_prefix}
            SELECT c.id, c.document_id, c.content, c.metadata,
                   1 - (c.embedding <=> CAST(:vector AS vector)) AS score
            {dense_source}
            ORDER BY c.embedding <=> CAST(:vector AS vector)
            LIMIT :limit
        """),
        {
            "vector": vector_str,
            **params,
        },
    )
    dense_rows = dense_results.fetchall()

    sparse_result = await db.execute(
        text(f"""
        WITH keyword_query AS (
            SELECT CAST(string_agg(
                '(' || CAST(plainto_tsquery('simple', lexeme) AS text) || ')', ' | '
            ) AS tsquery) AS query
            FROM unnest(tsvector_to_array(to_tsvector('simple', :query))) AS t(lexeme)
            WHERE ts_lexize('english_stem', lexeme) IS DISTINCT FROM ARRAY[]::text[]
        )
        SELECT c.id, c.document_id, c.content, c.metadata,
               ts_rank_cd(to_tsvector('simple', c.content), q.query) AS score
        {eligible_chunks}
        CROSS JOIN keyword_query AS q
        WHERE {document_filter}
          AND to_tsvector('simple', c.content) @@ q.query
        ORDER BY score DESC, c.id LIMIT :limit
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
            dense_similarity=float(row.score),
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
        chunks[chunk.chunk_id] = replace(
            chunks.get(chunk.chunk_id, chunk), keyword_match=True
        )

    sorted_ids = sorted(scores.keys(), key=lambda x: scores[x], reverse=True)

    return [chunks[cid] for cid in sorted_ids[:top_k]]
