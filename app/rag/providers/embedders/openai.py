from openai import AsyncOpenAI

from app.core.config import settings
from app.rag.interfaces import BaseEmbedder
from app.services.ai_usage import meter_openai


class OpenAIEmbedder(BaseEmbedder):
    def __init__(self, model: str = "text-embedding-3-small"):
        self.client = AsyncOpenAI(
            api_key=settings.OPENAI_API_KEY, max_retries=0, timeout=60
        )
        self.model = model

    async def aclose(self) -> None:
        await self.client.close()

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        async with meter_openai(self.model, "embedding", texts) as usage:
            response = await self.client.embeddings.create(
                input=texts, model=self.model
            )
            usage.record(response.usage.prompt_tokens)
            return [item.embedding for item in response.data]

    async def embed_query(self, text: str) -> list[float]:
        vectors = await self.embed([text])
        return vectors[0]
