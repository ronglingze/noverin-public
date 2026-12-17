"""LiteLLM SDK transport; retain Noverin's response and safety contract."""
from __future__ import annotations

import copy
import os
from importlib import import_module
from ipaddress import ip_address
from typing import Any
from urllib.parse import urlsplit
from urllib.request import getproxies_environment, proxy_bypass_environment
from uuid import uuid4

from .types import DeltaSink, ModelReply, parse_model_tool_call
from .usage import _model_usage, _openai_cache_usage

os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
litellm = import_module("litellm")
# Suppress SDK provider-help banners, not request exceptions or warning logs.
litellm.suppress_debug_info = True
_PROVIDER = {"openai": "openai", "anthropic": "anthropic", "deepseek": "deepseek", "qwen": "dashscope"}


def _dump(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else value.model_dump(exclude_none=True)


def _usage(payload: dict[str, Any], *, responses: bool = False) -> dict[str, int]:
    inp = int(payload.get("input_tokens" if responses else "prompt_tokens") or 0)
    out = int(payload.get("output_tokens" if responses else "completion_tokens") or 0)
    return _model_usage(inp, out, int(payload.get("total_tokens") or inp + out),
                        **_openai_cache_usage(payload, "input_tokens_details" if responses else "prompt_tokens_details"))


def _chat_reply(payload: dict[str, Any], *, interrupted: bool = False) -> ModelReply:
    choice = (payload.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    reason = "stream_interrupted" if interrupted else (choice.get("finish_reason") or "stream_interrupted")
    calls = [
        parse_model_tool_call(
            call.get("id") or uuid4().hex, (call.get("function") or {}).get("name", ""),
            (call.get("function") or {}).get("arguments"),
            truncated=reason in {"length", "max_tokens", "model_context_window_exceeded", "stream_interrupted", "incomplete"},
        )
        for call in message.get("tool_calls") or []
    ]
    return ModelReply(message.get("content"), message.get("reasoning_content") or message.get("reasoning"),
                      calls, _usage(payload.get("usage") or {}), stop_reason=reason)


def _responses_reply(payload: dict[str, Any]) -> ModelReply:
    texts, reasoning, calls = [], [], []
    status = payload.get("status")
    for item in payload.get("output") or []:
        if item.get("type") == "message":
            texts.extend(part.get("text", "") for part in item.get("content") or []
                         if part.get("type") in {"output_text", "text"})
        elif item.get("type") == "reasoning":
            reasoning.extend(part.get("text", "") for part in item.get("summary") or []
                             if part.get("type") == "summary_text")
        elif item.get("type") == "function_call":
            calls.append(parse_model_tool_call(
                item.get("call_id") or item.get("id") or uuid4().hex, item.get("name", ""),
                item.get("arguments"), truncated=status != "completed",
            ))
    return ModelReply("\n".join(texts) or None, "\n".join(reasoning) or None, calls,
                      _usage(payload.get("usage") or {}, responses=True),
                      stop_reason=status if status in {"completed", "incomplete"} else "stream_interrupted")


def _chat_messages(messages: list[dict[str, Any]], provider: str, include_tools: bool) -> list[dict[str, Any]]:
    result = copy.deepcopy(messages)
    for item in result:
        reasoning = item.pop("reasoning", None)
        if provider == "deepseek" and include_tools and item.get("role") == "assistant":
            if reasoning or item.get("tool_calls"):
                item["reasoning_content"] = reasoning or ""
        if item.get("role") == "user" and isinstance(item.get("content"), list):
            for index, block in enumerate(item["content"]):
                if block.get("type") == "image" and block.get("source", {}).get("type") == "base64":
                    source = block["source"]
                    item["content"][index] = {"type": "image_url", "image_url": {
                        "url": f"data:{source['media_type']};base64,{source['data']}",
                    }}
    return result


def _responses_input(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    items = []
    for message in messages:
        role, content = message["role"], message.get("content")
        if role == "tool":
            items.append({"type": "function_call_output", "call_id": message["tool_call_id"], "output": content or ""})
            continue
        calls = message.get("tool_calls") or []
        if content or not calls:
            items.append({"role": role, "content": content or ""})
        for call in calls:
            function = call["function"]
            items.append({"type": "function_call", "call_id": call["id"],
                          "name": function["name"], "arguments": function["arguments"]})
    return items


def _require_loopback_proxy_bypass(base_url: str) -> None:
    endpoint = urlsplit(base_url)
    host = endpoint.hostname or ""
    try:
        local = ip_address(host).is_loopback
    except ValueError:
        local = host.lower().rstrip(".") == "localhost"
    proxies = getproxies_environment()
    if local and (proxies.get(endpoint.scheme) or proxies.get("all")) and not (
        proxy_bypass_environment(endpoint.netloc, proxies) or proxy_bypass_environment(host, proxies)
    ):
        raise ValueError("Local model endpoint must bypass proxies. Add its host to NO_PROXY before starting Noverin.")


class LiteLLMTransport:
    def __init__(self, *, provider: str, model: str, base_url: str, api_key: str,
                 api_style: str | None = None, max_output_tokens: int | None = None,
                 reasoning_effort: str | None = None):
        self.provider = provider
        self.model = model
        self.base_url = base_url
        self.api_key = api_key
        self.api_style = api_style
        self.max_output_tokens = max_output_tokens
        self.reasoning_effort = reasoning_effort

    async def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], *,
                       on_text_delta: DeltaSink | None = None,
                       on_reasoning_delta: DeltaSink | None = None) -> ModelReply:
        _require_loopback_proxy_bypass(self.base_url)
        streaming = on_text_delta is not None or on_reasoning_delta is not None
        common: dict[str, Any] = {
            "api_base": self.base_url, "api_key": self.api_key, "timeout": 120,
            "num_retries": 0, "max_retries": 0, "stream": streaming,
        }
        if self.api_style == "responses" and self.provider != "anthropic":
            common["model"] = f"openai/{self.model}"
            if tools:
                common["tools"] = [{"type": "function", **tool["function"], "strict": False} for tool in tools]
            if self.max_output_tokens:
                common["max_output_tokens"] = self.max_output_tokens
            response = await litellm.aresponses(input=_responses_input(messages), **common)
            if not streaming or not hasattr(response, "__aiter__"):
                return _responses_reply(_dump(response))
            return await self._stream_responses(response, on_text_delta, on_reasoning_delta)
        prefix = _PROVIDER.get(self.provider, "openai")
        common["model"] = f"{prefix}/{self.model}"
        if self.provider == "deepseek" and self.reasoning_effort is not None:
            # LiteLLM's named argument is mapped to a thinking toggle.
            common["extra_body"] = {"reasoning_effort": self.reasoning_effort}
        prepared = _chat_messages(messages, self.provider, bool(tools))
        if tools:
            common.update(tools=tools, tool_choice="auto")
        if self.max_output_tokens:
            common["max_tokens"] = self.max_output_tokens
        elif self.provider == "anthropic":
            common["max_tokens"] = 4096
        if streaming and self.provider != "qwen":
            common["stream_options"] = {"include_usage": True}
        response = await litellm.acompletion(messages=prepared, **common)
        if not streaming or not hasattr(response, "__aiter__"):
            return _chat_reply(_dump(response))
        return await self._stream_chat(response, prepared, on_text_delta, on_reasoning_delta)

    @staticmethod
    async def _stream_chat(stream: Any, messages: list[dict[str, Any]],
                           on_text_delta: DeltaSink | None, on_reasoning_delta: DeltaSink | None) -> ModelReply:
        chunks: list[Any] = []
        terminal = False
        actual_usage: dict[str, Any] = {}
        texts: list[str] = []
        reasoning: list[str] = []
        try:
            async for chunk in stream:
                chunks.append(chunk)
                payload = _dump(chunk)
                actual_usage = payload.get("usage") or actual_usage
                for choice in payload.get("choices") or []:
                    terminal = terminal or bool(choice.get("finish_reason"))
                    delta = choice.get("delta") or {}
                    if value := delta.get("content"):
                        texts.append(value)
                        if on_text_delta:
                            await on_text_delta(value)
                    if value := delta.get("reasoning_content") or delta.get("reasoning"):
                        reasoning.append(value)
                        if on_reasoning_delta:
                            await on_reasoning_delta(value)
        finally:
            if close := getattr(stream, "aclose", None):
                await close()
        if not chunks:
            return ModelReply(None, None, [], {}, stop_reason="stream_interrupted")
        # Same aggregation API as OpenHands: no local tool-argument fragment assembly.
        combined = litellm.stream_chunk_builder(chunks, messages=messages) if terminal else None
        payload = _dump(combined) if combined is not None else {}
        if actual_usage:
            payload["usage"] = actual_usage
        reply = _chat_reply(payload, interrupted=not terminal or combined is None)
        return ModelReply("".join(texts) or reply.content, "".join(reasoning) or reply.reasoning,
                          reply.tool_calls, reply.usage, stop_reason=reply.stop_reason)

    @staticmethod
    async def _stream_responses(stream: Any, on_text_delta: DeltaSink | None,
                                on_reasoning_delta: DeltaSink | None) -> ModelReply:
        final = None
        texts: list[str] = []
        reasoning: list[str] = []
        try:
            async for event in stream:
                payload = _dump(event)
                kind = payload.get("type")
                if kind == "response.output_text.delta":
                    value = str(payload.get("delta") or "")
                    texts.append(value)
                    if value and on_text_delta:
                        await on_text_delta(value)
                elif kind in {"response.reasoning_summary_text.delta", "response.reasoning_text.delta"}:
                    value = str(payload.get("delta") or "")
                    reasoning.append(value)
                    if value and on_reasoning_delta:
                        await on_reasoning_delta(value)
                elif kind in {"response.completed", "response.incomplete", "response.failed"}:
                    final = payload.get("response")
        finally:
            if close := getattr(stream, "aclose", None):
                await close()
        if final is None:
            return ModelReply("".join(texts) or None, "".join(reasoning) or None, [], {},
                              stop_reason="stream_interrupted")
        reply = _responses_reply(final)
        return ModelReply("".join(texts) or reply.content, "".join(reasoning) or reply.reasoning,
                          reply.tool_calls, reply.usage, stop_reason=reply.stop_reason)
