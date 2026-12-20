import json
from collections.abc import AsyncGenerator

from openai import NOT_GIVEN, AsyncOpenAI

from app.core.config import settings
from app.rag.interfaces import BaseLLM, StructuredOutputRefused
from app.services.ai_usage import meter_openai

MAX_ANSWER_TOKENS = 400


class OpenAILLM(BaseLLM):
    def __init__(self, model: str = "gpt-6-luna"):
        self.client = AsyncOpenAI(
            api_key=settings.OPENAI_API_KEY, max_retries=0, timeout=60
        )
        self.model = model

    async def generate(
        self,
        prompt: str,
        system: str,
        temperature: float = 0.7,
        *,
        response_schema: dict | None = None,
    ) -> AsyncGenerator[str, None]:
        supports_no_reasoning = self.model.startswith(("gpt-6-luna", "gpt-6-sol"))
        refused = False
        metered_inputs = (system, prompt)
        if response_schema is not None:
            metered_inputs += (json.dumps(response_schema),)
        async with meter_openai(
            self.model, "chat", metered_inputs, max_output=MAX_ANSWER_TOKENS
        ) as usage:
            stream = await self.client.chat.completions.create(
                model=self.model,
                temperature=temperature,
                reasoning_effort="none" if supports_no_reasoning else NOT_GIVEN,
                max_completion_tokens=MAX_ANSWER_TOKENS,
                stream=True,
                stream_options={"include_usage": True},
                response_format=(
                    {
                        "type": "json_schema",
                        "json_schema": {
                            "name": "folio_answer",
                            "strict": True,
                            "schema": response_schema,
                        },
                    }
                    if response_schema is not None
                    else NOT_GIVEN
                ),
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ],
            )
            async with stream as chunks:
                async for chunk in chunks:
                    if chunk.usage is not None:
                        usage.record(
                            chunk.usage.prompt_tokens, chunk.usage.completion_tokens
                        )
                    if chunk.choices:
                        delta = chunk.choices[0].delta
                        if response_schema is not None and delta.refusal:
                            refused = True
                        if delta.content is not None:
                            yield delta.content
        if refused:
            raise StructuredOutputRefused
