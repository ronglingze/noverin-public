from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

import httpx
import openai

from .types import DeltaSink, ModelReply
from ..config import Settings
from .transport import LiteLLMTransport


class ModelClient:
    """把不同模型提供商的响应统一为 ModelReply。"""

    def __init__(
        self, settings: Settings, model_config: dict[str, Any] | None = None,
        *, prepare_messages: Callable[[list[dict[str, Any]], str, str | None], list[dict[str, Any]]] | None = None,
    ):
        self.settings = settings
        self.config = model_config or {}
        self.prepare_messages = prepare_messages

    async def complete(
        self,
        messages: list[dict[str, Any]],
        extra_tools: list[dict[str, Any]] | None = None,
        base_tools: list[dict[str, Any]] | None = None,
        on_text_delta: DeltaSink | None = None,
        on_reasoning_delta: DeltaSink | None = None,
        *,
        max_output_tokens: int | None = None,
    ) -> ModelReply:
        emitted = False

        async def text_sink(delta: str) -> None:
            nonlocal emitted
            emitted = True
            if on_text_delta:
                await on_text_delta(delta)

        async def reasoning_sink(delta: str) -> None:
            nonlocal emitted
            emitted = True
            if on_reasoning_delta:
                await on_reasoning_delta(delta)

        # 只有尚未向界面发出流式内容时才重试，避免用户看到重复片段。
        for attempt in range(3):
            try:
                return await self._complete_once(
                    messages,
                    extra_tools,
                    base_tools,
                    on_text_delta=text_sink if on_text_delta else None,
                    on_reasoning_delta=reasoning_sink if on_reasoning_delta else None,
                    max_output_tokens=max_output_tokens,
                )
            except (httpx.TimeoutException, httpx.NetworkError, httpx.HTTPStatusError,
                    openai.APIConnectionError, openai.APIStatusError) as exc:
                status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else (
                    exc.status_code if isinstance(exc, openai.APIStatusError) else None
                )
                transient = status is None or status == 429 or status >= 500
                if attempt >= 2 or emitted or not transient:
                    raise RuntimeError(self._model_error(exc)) from exc
                await asyncio.sleep(0.4 * (2**attempt))
        raise RuntimeError("model request failed")

    async def _complete_once(
        self,
        messages: list[dict[str, Any]],
        extra_tools: list[dict[str, Any]] | None = None,
        base_tools: list[dict[str, Any]] | None = None,
        on_text_delta: DeltaSink | None = None,
        on_reasoning_delta: DeltaSink | None = None,
        *,
        max_output_tokens: int | None = None,
    ) -> ModelReply:
        provider = self.config.get("provider", self.settings.provider)
        api_key, model, base_url = self._credentials()
        if not api_key:
            return ModelReply("模型尚未配置。请在设置中填写 API Key、模型和服务地址。", None, [],
                              {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0})
        adapter = LiteLLMTransport(
            provider=str(provider), model=model, base_url=base_url, api_key=api_key,
            api_style=self.config.get("api_style"),
            max_output_tokens=max_output_tokens or self.config.get("max_output_tokens"),
            reasoning_effort=self.config.get("reasoning_effort"),
        )
        model_messages = (
            self.prepare_messages(messages, str(provider), self.config.get("api_style"))
            if self.prepare_messages is not None else messages
        )
        return await adapter.complete(
            model_messages, (base_tools or []) + (extra_tools or []),
            on_text_delta=on_text_delta, on_reasoning_delta=on_reasoning_delta,
        )

    def _credentials(self) -> tuple[str, str, str]:
        api_key = self.config.get("api_key") or (self.settings.api_key if self.config.get("provider", self.settings.provider) == self.settings.provider else "")
        model = self.config.get("model") or self.settings.model
        base_url = (self.config.get("base_url") or self.settings.base_url).rstrip("/")
        credential_url = self.config.get("credential_base_url")
        if api_key and "credential_base_url" in self.config and (
            not credential_url or self._origin(credential_url) != self._origin(base_url)
        ):
            raise ValueError("The scoped model URL does not match the configured credential endpoint")
        return api_key, model, base_url

    @staticmethod
    def _origin(url: str) -> tuple[str, str | None, int | None]:
        parts = urlsplit(url)
        return parts.scheme, parts.hostname, parts.port or {"http": 80, "https": 443}.get(parts.scheme)

    @staticmethod
    def _model_error(exc: Exception) -> str:
        if isinstance(exc, (httpx.HTTPStatusError, openai.APIStatusError)):
            response = getattr(exc, "response", None)
            status = getattr(exc, "status_code", None) or (response.status_code if response is not None else None)
            if response is None:
                return f"Model provider returned HTTP {status or 'unknown'}"
            request_id = response.headers.get("x-request-id") or response.headers.get("request-id")
            try:
                detail = response.text[:800]
            except httpx.ResponseNotRead:
                detail = ""
            suffix = f" request_id={request_id}" if request_id else ""
            return f"Model provider returned HTTP {status}.{suffix} {detail}".strip()
        if isinstance(exc, (httpx.TimeoutException, openai.APITimeoutError)):
            return "Model provider request timed out"
        return f"Model provider network error: {exc}"
