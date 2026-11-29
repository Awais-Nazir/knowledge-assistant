from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from openai import NOT_GIVEN

from app.rag.providers.llms.openai import OpenAILLM
from app.services.ai_usage import TokenCount


class OpenAIStreamingTests(IsolatedAsyncioTestCase):
    async def test_luna_uses_compatible_options_and_streams_text(self):
        create, output, usage = await self.stream_answer("gpt-6-luna")
        options = create.await_args.kwargs

        self.assertEqual(options["reasoning_effort"], "none")
        self.assertEqual(options["max_completion_tokens"], 400)
        self.assertEqual(options["temperature"], 0.3)
        self.assertTrue(options["stream"])
        self.assertEqual(options["stream_options"], {"include_usage": True})
        self.assertEqual(output, ["Ready"])
        self.assertEqual((usage.input_tokens, usage.output_tokens), (25, 4))

    async def test_legacy_model_streams_with_the_same_output_cap(self):
        create, output, _ = await self.stream_answer("gpt-4o-mini")
        options = create.await_args.kwargs

        self.assertIs(options["reasoning_effort"], NOT_GIVEN)
        self.assertEqual(options["max_completion_tokens"], 400)
        self.assertEqual(options["temperature"], 0.3)
        self.assertEqual(output, ["Ready"])

    async def test_structured_answer_requests_a_strict_schema_and_preserves_usage(self):
        schema = {"type": "object", "properties": {}, "additionalProperties": False}
        create, output, usage = await self.stream_answer("gpt-6-luna", schema)
        self.assertEqual(
            create.await_args.kwargs["response_format"],
            {
                "type": "json_schema",
                "json_schema": {
                    "name": "folio_answer",
                    "strict": True,
                    "schema": schema,
                },
            },
        )
        self.assertEqual(output, ["Ready"])
        self.assertEqual((usage.input_tokens, usage.output_tokens), (25, 4))

    async def stream_answer(self, model, schema=None):
        usage = TokenCount()

        async def chunks():
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(delta=SimpleNamespace(content=None, refusal=None))
                ],
                usage=None,
            )
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content="Ready", refusal=None)
                    )
                ],
                usage=None,
            )
            yield SimpleNamespace(
                choices=[], usage=SimpleNamespace(prompt_tokens=25, completion_tokens=4)
            )

        @asynccontextmanager
        async def stream():
            yield chunks()

        @asynccontextmanager
        async def meter(*args, **kwargs):
            yield usage

        with (
            patch("app.rag.providers.llms.openai.AsyncOpenAI") as client,
            patch("app.rag.providers.llms.openai.meter_openai", new=meter),
        ):
            create = AsyncMock(return_value=stream())
            client.return_value.chat.completions.create = create
            llm = OpenAILLM(model=model)
            output = [
                item
                async for item in llm.generate(
                    "Hello", "System", temperature=0.3, response_schema=schema
                )
            ]

        return create, output, usage
