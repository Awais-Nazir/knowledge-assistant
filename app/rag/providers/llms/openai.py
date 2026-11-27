from collections.abc import AsyncGenerator

from openai import NOT_GIVEN, AsyncOpenAI

from app.core.config import settings
from app.rag.interfaces import BaseLLM


class OpenAILLM(BaseLLM):
    def __init__(self, model: str = "gpt-6-luna"):
        self.client = AsyncOpenAI(api_key=settings.OPENAI_API_KEY)
        self.model = model

    async def generate(
        self,
        prompt: str,
        system: str,
        temperature: float = 0.7,
    ) -> AsyncGenerator[str, None]:
        is_luna = self.model == "gpt-6-luna" or self.model.startswith("gpt-6-luna-")
        stream = await self.client.chat.completions.create(
            model=self.model,
            temperature=temperature,
            reasoning_effort="none" if is_luna else NOT_GIVEN,
            max_completion_tokens=400 if is_luna else NOT_GIVEN,
            stream=True,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
        )
        async for chunk in stream:
            delta = chunk.choices[0].delta.content
            if delta is not None:
                yield delta
