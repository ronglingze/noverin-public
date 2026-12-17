"""Explicit opt-in OpenAI-compatible embedding endpoint."""

from __future__ import annotations

from openai import AsyncOpenAI


class EmbeddingClient:
    def __init__(self, *, model: str, base_url: str, api_key: str):
        self.model, self.base_url, self.api_key = model, base_url, api_key

    async def embed(self, texts: list[str]) -> list[list[float]]:
        async with AsyncOpenAI(api_key=self.api_key or "local", base_url=self.base_url,
                               timeout=10, max_retries=0) as client:
            response = await client.embeddings.create(model=self.model, input=texts)
        return [list(item.embedding) for item in sorted(response.data, key=lambda item: item.index)]
