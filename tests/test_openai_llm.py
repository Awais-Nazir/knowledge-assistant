from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from openai import NOT_GIVEN

from app.rag.providers.llms.openai import OpenAILLM


class OpenAIStreamingTests(IsolatedAsyncioTestCase):
    async def test_luna_uses_compatible_options_and_streams_text(self):
        create, output = await self.stream_answer("gpt-6-luna")
        options = create.await_args.kwargs

        self.assertEqual(options["reasoning_effort"], "none")
        self.assertEqual(options["max_completion_tokens"], 400)
        self.assertEqual(options["temperature"], 0.3)
        self.assertTrue(options["stream"])
        self.assertEqual(output, ["Ready"])

    async def test_legacy_model_keeps_its_previous_request_options(self):
        create, output = await self.stream_answer("gpt-4o-mini")
        options = create.await_args.kwargs

        self.assertIs(options["reasoning_effort"], NOT_GIVEN)
        self.assertIs(options["max_completion_tokens"], NOT_GIVEN)
        self.assertEqual(options["temperature"], 0.3)
        self.assertEqual(output, ["Ready"])

    async def stream_answer(self, model):
        async def chunks():
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content=None))]
            )
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content="Ready"))]
            )

        with patch("app.rag.providers.llms.openai.AsyncOpenAI") as client:
            create = AsyncMock(return_value=chunks())
            client.return_value.chat.completions.create = create
            llm = OpenAILLM(model=model)
            output = [
                item async for item in llm.generate("Hello", "System", temperature=0.3)
            ]

        return create, output
