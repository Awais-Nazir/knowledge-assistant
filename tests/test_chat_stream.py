import json
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.schemas.chat import ChatRequest
from app.services.chat_service import ChatService


class ChatStreamingTests(unittest.IsolatedAsyncioTestCase):
    async def test_memory_waits_for_full_batch_and_advances_beyond_fifty(self):
        service = ChatService()
        db = SimpleNamespace(scalar=AsyncMock(return_value=True))
        session_id, owner = uuid.uuid4(), uuid.uuid4()
        turn = SimpleNamespace(role="user", content="When do you open?")
        prompts = []

        async def summarize(prompt, **kwargs):
            prompts.append(json.loads(prompt))
            yield "Updated hours"

        with (
            patch("app.services.chat_service.chat_message_repo") as messages,
            patch("app.services.chat_service.memory_repo") as memory,
            patch(
                "app.rag.factory.get_llm",
                return_value=SimpleNamespace(generate=summarize),
            ),
        ):
            memory.get_by_session = AsyncMock(
                return_value=SimpleNamespace(
                    summary="questions-v1:Opening hours", summarized_up_to=50
                )
            )
            memory.create_or_update = AsyncMock()
            messages.get_summary_batch = AsyncMock(
                side_effect=[[turn] * 9, [turn] * 10]
            )
            await service._update_memory(db, session_id, owner)
            self.assertEqual(prompts, [])
            await service._update_memory(db, session_id, owner)
            messages.get_summary_batch.assert_awaited_with(
                db, session_id, offset=50, limit=10
            )
            self.assertEqual(prompts[0]["previous_summary"], "Opening hours")
            self.assertEqual(len(prompts[0]["recent_turns"]), 10)
            memory.create_or_update.assert_awaited_once_with(
                db,
                session_id=session_id,
                user_id=owner,
                summary="questions-v1:Updated hours",
                summarized_up_to=60,
            )

    async def test_stream_and_saved_answer_share_source_order(self):
        service = ChatService()
        session = SimpleNamespace(id=uuid.uuid4(), title="New conversation")
        service.get_or_create_session = AsyncMock(return_value=session)
        db = SimpleNamespace(
            commit=AsyncMock(),
            scalar=AsyncMock(return_value=False),
            rollback=AsyncMock(),
            execute=AsyncMock(return_value=SimpleNamespace(first=lambda: (1,))),
        )
        document_id = uuid.uuid4()
        db.scalars = AsyncMock(return_value=[document_id])
        source = {
            "document_id": str(document_id),
            "chunk_id": "1",
            "document_name": "notes.txt",
            "page_number": None,
            "content_preview": "Original passage",
        }

        async def pipeline(**kwargs):
            kwargs["citations"].append(source)

            async def tokens():
                yield "Hello "
                yield "world\n"

            return tokens()

        with (
            patch("app.services.chat_service.chat_message_repo") as messages,
            patch("app.services.chat_service.memory_repo") as memory,
            patch(
                "app.services.chat_service.run_rag_pipeline", side_effect=pipeline
            ) as retrieval,
        ):
            messages.get_session_messages = AsyncMock(
                return_value=[
                    SimpleNamespace(role="assistant", content="deleted answer")
                ]
            )
            messages.create_message = AsyncMock()
            memory.get_by_session = AsyncMock(
                return_value=SimpleNamespace(summary="deleted summary")
            )
            stream = await service.chat(
                db,
                user := SimpleNamespace(id=uuid.uuid4(), time_zone="UTC"),
                ChatRequest(message="Summarize"),
            )
            first = await anext(stream)
            retrieval.assert_not_awaited()
            self.assertEqual(first, {"type": "session", "session_id": str(session.id)})
            events = [event async for event in stream]
            self.assertEqual(events[0]["citations"], [source])
            self.assertEqual(
                "".join(e["content"] for e in events if e["type"] == "token"),
                "Hello world\n",
            )
            saved = messages.create_message.call_args.kwargs
            self.assertEqual(saved["content"], "Hello world\n")
            self.assertEqual(saved["citations"], [source])

            self.assertEqual(retrieval.call_args.kwargs["recent_messages"], [])
            self.assertIsNone(retrieval.call_args.kwargs["memory_summary"])

            db.scalars.return_value = []
            messages.create_message.reset_mock()
            stream = await service.chat(
                db, user, ChatRequest(message="Repeat the answer")
            )
            events = [event async for event in stream]
            self.assertEqual(events[1]["citations"], [])
            self.assertIn("changed", events[2]["content"])
            messages.create_message.assert_awaited_once()
