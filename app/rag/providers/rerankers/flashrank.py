import asyncio
import os
from functools import lru_cache

from app.rag.interfaces import BaseReranker, RerankedChunk


@lru_cache(maxsize=1)
def _load_ranker():
    from flashrank import Ranker

    cache_dir = os.environ.get("FLASHRANK_CACHE_DIR")
    return Ranker(cache_dir=cache_dir) if cache_dir else Ranker()


class FlashRankReranker(BaseReranker):
    """
    Local reranker — no API cost, runs on CPU.
    Uses the bundled model in production and a writable local cache in development.
    """

    async def rerank(
        self,
        query: str,
        documents: list[str],
        top_n: int = 5,
    ) -> list[RerankedChunk]:
        if not documents:
            return []

        from flashrank import RerankRequest

        ranker = _load_ranker()
        request = RerankRequest(
            query=query,
            passages=[{"index": i, "text": doc} for i, doc in enumerate(documents)],
        )

        results = await asyncio.to_thread(ranker.rerank, request)
        reranked = [
            RerankedChunk(
                index=r["index"],
                score=r["score"],
                text=r["text"],
                metadata={},
            )
            for r in results[:top_n]
        ]

        return reranked
