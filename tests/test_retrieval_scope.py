import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.models import Bot, BotSource, Document, DocumentChunk, DocumentStatus, User
from app.rag.hybrid_retriever import (
    PrivateDocumentScope,
    PublishedBotScope,
    RetrievedChunk,
    hybrid_retrieve,
)
from app.rag.pipeline import run_rag_pipeline

TEST_DATABASE_URL = os.environ.get("FOLIO_TEST_DATABASE_URL")


class RetrievalScopeTests(unittest.IsolatedAsyncioTestCase):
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
        model = Mock()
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
            self.assertEqual(
                await document_ids(PublishedBotScope(first.id, first_bot.id)),
                {published.id},
            )

            source = await db.get(BotSource, (first_bot.id, published.id))
            await db.delete(source)
            await db.flush()
            embedder.embed_query.reset_mock()
            self.assertEqual(
                await document_ids(PublishedBotScope(first.id, first_bot.id)), set()
            )
            embedder.embed_query.assert_not_called()
