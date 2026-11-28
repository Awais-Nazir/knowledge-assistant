import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.schemas.chat import ChatRequest
from app.services.chat_service import ChatService


class ChatStreamingTests(unittest.IsolatedAsyncioTestCase):
    async def test_stream_and_saved_answer_share_source_order(self):
        service = ChatService()
        session = SimpleNamespace(id=uuid.uuid4(), title="New conversation")
        service.get_or_create_session = AsyncMock(return_value=session)
        db = SimpleNamespace(
            commit=AsyncMock(),
            execute=AsyncMock(return_value=SimpleNamespace(first=lambda: (1,))),
        )
        source = {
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
            messages.get_session_messages = AsyncMock(return_value=[])
            messages.create_message = AsyncMock()
            memory.get_by_session = AsyncMock(return_value=None)
            stream = await service.chat(
                db, SimpleNamespace(id=uuid.uuid4()), ChatRequest(message="Summarize")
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
