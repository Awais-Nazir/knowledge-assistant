import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings
from app.models import Bot, BotSource, Document, DocumentChunk, DocumentStatus, User
from app.rag.hybrid_retriever import (
    PrivateDocumentScope,
    PublishedBotScope,
    RetrievedChunk,
    hybrid_retrieve,
)
from app.rag.pipeline import rank_chunks, run_rag_pipeline

TEST_DATABASE_URL = os.environ.get("FOLIO_TEST_DATABASE_URL")


class RetrievalScopeTests(unittest.IsolatedAsyncioTestCase):
    async def test_relevance_gate_requires_weak_dense_and_no_keyword_evidence(self):
        owner = uuid4()
        scope = PublishedBotScope(owner, uuid4())
        chunk = RetrievedChunk(
            uuid4(), uuid4(), "Café hours", {}, 0.1, dense_similarity=0.1
        )
        rerank = AsyncMock(return_value=[SimpleNamespace(index=0)])
        with (
            patch.object(settings, "HOSTED_MIN_DENSE_SIMILARITY", 0.2),
            patch("app.rag.pipeline.get_embedder"),
            patch(
                "app.rag.pipeline.get_reranker",
                return_value=SimpleNamespace(rerank=rerank),
            ),
            patch(
                "app.rag.pipeline.hybrid_retrieve", new=AsyncMock(return_value=[chunk])
            ),
        ):
            self.assertEqual(await rank_chunks(None, "Weather?", scope), [])
            rerank.assert_not_awaited()
            self.assertEqual(
                await rank_chunks(None, "Weather?", PrivateDocumentScope(owner)),
                [chunk],
            )
            chunk.keyword_match = True
            self.assertEqual(await rank_chunks(None, "Café hours?", scope), [chunk])

    async def test_empty_selection_never_loads_the_workspace_or_calls_ai(self):
        db = SimpleNamespace(scalar=AsyncMock(return_value=False), execute=AsyncMock())
        embedder = SimpleNamespace(embed_query=AsyncMock())
        owner, bot_id = uuid4(), uuid4()

        for scope in (
            PrivateDocumentScope(owner, ()),
            PublishedBotScope(owner, bot_id),
        ):
            self.assertEqual(
                await hybrid_retrieve(db, embedder, "Hours", scope=scope), []
            )

        db.scalar.assert_awaited_once()
        db.execute.assert_not_called()
        embedder.embed_query.assert_not_called()

    async def test_bot_prompt_never_receives_private_history(self):
        chunk = RetrievedChunk(uuid4(), uuid4(), "The café opens at 9.", {}, 1.0)

        async def generate(**kwargs):
            yield (
                '{"status":"answered","answer":"At 9. [Source 1]",'
                '"evidence":[{"source":1,"quote":"opens at 9"}]}'
            )

        model = Mock()
        model.generate.side_effect = generate
        citations = []
        scope = PublishedBotScope(uuid4(), uuid4())
        private_summary = "Private workspace summary"
        private_message = "Private workspace message"

        with (
            patch("app.rag.pipeline.get_embedder"),
            patch(
                "app.rag.pipeline.hybrid_retrieve", new=AsyncMock(return_value=[chunk])
            ) as retrieve,
            patch(
                "app.rag.pipeline.get_reranker",
                return_value=SimpleNamespace(
                    rerank=AsyncMock(return_value=[SimpleNamespace(index=0)])
                ),
            ),
            patch("app.rag.pipeline.get_llm", return_value=model),
        ):
            await run_rag_pipeline(
                None,
                "Opening hours?",
                scope=scope,
                memory_summary=private_summary,
                recent_messages=[{"role": "user", "content": private_message}],
                citations=citations,
            )

        self.assertIs(retrieve.await_args.kwargs["scope"], scope)
        prompt = model.generate.call_args.kwargs["prompt"]
        self.assertIn(chunk.content, prompt)
        self.assertNotIn(private_summary, prompt)
        self.assertNotIn(private_message, prompt)
        self.assertEqual(
            [citation["document_id"] for citation in citations],
            [str(chunk.document_id)],
        )


@unittest.skipUnless(TEST_DATABASE_URL, "Requires a migrated PostgreSQL test database")
class RetrievalScopeDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def test_clinic_eval_seeds_multiple_pages_with_source_metadata(self):
        from tests.clinic_eval import seed

        engine = create_async_engine(TEST_DATABASE_URL)
        self.addAsyncCleanup(engine.dispose)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        vector = [1.0] + [0.0] * 1535
        embedder = SimpleNamespace(
            embed=AsyncMock(side_effect=lambda chunks: [vector] * len(chunks))
        )
        with (
            patch("tests.clinic_eval.AsyncSessionLocal", sessions),
            patch("tests.clinic_eval.get_embedder", return_value=embedder),
        ):
            owner, _, cases = await seed()
        try:
            async with sessions() as db:
                chunks = list(
                    await db.scalars(
                        select(DocumentChunk).where(DocumentChunk.user_id == owner)
                    )
                )
            self.assertGreaterEqual(len(chunks), 10)
            self.assertEqual(
                {chunk.metadata_["page_number"] for chunk in chunks}, {1, 2}
            )
            self.assertEqual(
                {case["locale"] for case in cases}, {"English", "Urdu", "Roman Urdu"}
            )
        finally:
            async with sessions.begin() as db:
                await db.execute(delete(User).where(User.id == owner))

    async def test_both_searches_respect_workspace_readiness_and_bot_publication(self):
        engine = create_async_engine(TEST_DATABASE_URL)
        self.addAsyncCleanup(engine.dispose)
        vector = [1.0] + [0.0] * 1535
        embedder = SimpleNamespace(embed_query=AsyncMock(return_value=vector))

        async with AsyncSession(engine) as db:
            first, second = (
                User(
                    email=f"{uuid4()}@example.com",
                    full_name=name,
                    hashed_password="fixture",
                )
                for name in ("First owner", "Second owner")
            )
            db.add_all([first, second])
            await db.flush()
            first_bot, second_bot = Bot(user_id=first.id), Bot(user_id=first.id)
            db.add_all([first_bot, second_bot])
            published, other_bot_document, private, pending, foreign = (
                Document(
                    user_id=owner.id,
                    filename=f"{name}.pdf",
                    original_name=f"{name}.pdf",
                    mime_type="application/pdf",
                    file_size=1,
                    storage_path=f"{name}.pdf",
                    status=status,
                )
                for name, owner, status in (
                    ("published", first, DocumentStatus.READY),
                    ("other-bot", first, DocumentStatus.READY),
                    ("private", first, DocumentStatus.READY),
                    ("pending", first, DocumentStatus.PENDING),
                    ("foreign", second, DocumentStatus.READY),
                )
            )
            db.add_all([published, other_bot_document, private, pending, foreign])
            await db.flush()
            db.add_all(
                [
                    BotSource(
                        user_id=first.id, bot_id=first_bot.id, document_id=published.id
                    ),
                    BotSource(
                        user_id=first.id, bot_id=first_bot.id, document_id=pending.id
                    ),
                    BotSource(
                        user_id=first.id,
                        bot_id=second_bot.id,
                        document_id=other_bot_document.id,
                    ),
                ]
            )
            # Every chunk matches both the keyword query and the query vector.
            for document in (published, other_bot_document, private, pending, foreign):
                db.add(
                    DocumentChunk(
                        document_id=document.id,
                        user_id=document.user_id,
                        chunk_index=0,
                        content="Opening hours",
                        embedding=vector,
                    )
                )
            await db.flush()

            async def document_ids(scope):
                return {
                    chunk.document_id
                    for chunk in await hybrid_retrieve(
                        db, embedder, "hours", scope=scope
                    )
                }

            self.assertEqual(
                await document_ids(PrivateDocumentScope(first.id)),
                {published.id, other_bot_document.id, private.id},
            )
            self.assertEqual(
                await document_ids(
                    PrivateDocumentScope(first.id, (private.id, foreign.id))
                ),
                {private.id},
            )
            self.assertEqual(
                await document_ids(PublishedBotScope(first.id, first_bot.id)),
                {published.id},
            )
            self.assertEqual(
                await document_ids(PublishedBotScope(first.id, second_bot.id)),
                {other_bot_document.id},
            )
            self.assertEqual(
                await document_ids(PublishedBotScope(second.id, first_bot.id)), set()
            )

            await db.execute(
                update(DocumentChunk)
                .where(DocumentChunk.document_id == published.id)
                .values(embedding=None)
            )
            db.add_all(
                DocumentChunk(
                    document_id=published.id,
                    user_id=first.id,
                    chunk_index=index,
                    content=content,
                )
                for index, content in enumerate(
                    ("Saturday appointments", "How do I", "Flu shots"), start=1
                )
            )
            await db.flush()
            scope = PublishedBotScope(first.id, first_bot.id)
            self.assertEqual(
                {
                    (chunk.document_id, chunk.content)
                    for chunk in await hybrid_retrieve(
                        db,
                        embedder,
                        "How do I check the opening hours on 'Saturday'?",
                        scope=scope,
                    )
                },
                {
                    (published.id, "Opening hours"),
                    (published.id, "Saturday appointments"),
                },
            )
            self.assertEqual(
                await hybrid_retrieve(db, embedder, "How do I?", scope=scope), []
            )

            source = await db.get(BotSource, (first_bot.id, published.id))
            await db.delete(source)
            await db.flush()
            embedder.embed_query.reset_mock()
            self.assertEqual(
                await document_ids(PublishedBotScope(first.id, first_bot.id)), set()
            )
            embedder.embed_query.assert_not_called()

            from app.services.chat_service import sources_available

            citations = [{"document_id": str(private.id)}]
            self.assertTrue(await sources_available(db, first.id, citations))
            self.assertFalse(await sources_available(db, second.id, citations))
            self.assertFalse(
                await sources_available(db, first.id, citations, [published.id])
            )
            await db.execute(delete(Document).where(Document.id == private.id))
            self.assertFalse(await sources_available(db, first.id, citations))
            self.assertIsNone(
                await db.scalar(
                    select(DocumentChunk.id).where(
                        DocumentChunk.document_id == private.id
                    )
                )
            )
            self.assertNotIn(
                private.id, await document_ids(PrivateDocumentScope(first.id))
            )
