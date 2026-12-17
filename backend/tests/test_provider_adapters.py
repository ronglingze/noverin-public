"""Contract tests for the LiteLLM boundary, without live provider credentials."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from litellm.types.utils import ModelResponseStream

from noverin.llm import transport
from noverin.llm.transport import LiteLLMTransport, _chat_reply, _responses_input, _responses_reply


def adapter(provider="openai", api_style=None):
    return LiteLLMTransport(provider=provider, model="fixture", base_url="https://example.test/v1",
                            api_key="fixture", api_style=api_style, max_output_tokens=512)


def test_normalized_chat_reply_keeps_cache_usage_and_invalid_tool_arguments():
    reply = _chat_reply({
        "choices": [{"finish_reason": "tool_calls", "message": {"content": "ready", "reasoning_content": "thought",
            "tool_calls": [{"id": "bad", "function": {"name": "read", "arguments": "[1,2]"}}]}}],
        "usage": {"prompt_tokens": 19, "completion_tokens": 4, "total_tokens": 23,
                  "prompt_tokens_details": {"cached_tokens": 7, "cache_creation_tokens": 2}},
    })
    assert reply.content == "ready" and reply.reasoning == "thought"
    assert reply.usage["input_tokens"] == 19
    assert reply.usage["cached_input_tokens"] == 7
    assert reply.usage["cache_write_input_tokens"] == 2
    assert reply.usage["total_tokens"] == 23
    assert reply.tool_calls[0]["argument_error"]


@pytest.mark.parametrize("provider,prefix", [("openai", "openai"), ("anthropic", "anthropic"),
                                            ("deepseek", "deepseek"), ("qwen", "dashscope")])
async def test_chat_delegates_provider_translation(monkeypatch, provider, prefix):
    response = {"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]}
    call = AsyncMock(return_value=response)
    monkeypatch.setattr(transport.litellm, "acompletion", call)
    original = [{"role": "user", "content": "hello"}]
    reply = await adapter(provider).complete(original, [])
    kwargs = call.await_args.kwargs
    assert kwargs["model"] == f"{prefix}/fixture"
    assert kwargs["api_base"] == "https://example.test/v1"
    assert kwargs["api_key"] == "fixture"
    assert kwargs["max_tokens"] == 512 and kwargs["num_retries"] == 0
    assert kwargs["messages"] == original
    assert reply.content == "ok"


@pytest.mark.parametrize("finish", ["tool_calls", None])
async def test_chat_stream_uses_real_litellm_chunk_builder(monkeypatch, finish):
    chunks = [
        ModelResponseStream(id="id", model="fixture", choices=[{"index": 0, "delta": {
            "role": "assistant", "content": "ready", "tool_calls": [
                {"index": 0, "id": "c1", "type": "function",
                 "function": {"name": "read", "arguments": '{"path":'}}
            ]}}]),
        ModelResponseStream(id="id", model="fixture", choices=[{"index": 0, "finish_reason": finish,
            "delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"a"}'}}]}}]),
    ]

    async def stream():
        for chunk in chunks:
            yield chunk

    monkeypatch.setattr(transport.litellm, "acompletion", AsyncMock(return_value=stream()))
    sink = AsyncMock()
    reply = await adapter().complete([{"role": "user", "content": "read a"}], [], on_text_delta=sink)
    sink.assert_awaited_once_with("ready")
    if finish is None:
        assert reply.truncated and not reply.tool_calls
    else:
        assert reply.tool_calls == [{"id": "c1", "name": "read", "arguments": {"path": "a"}}]
        assert reply.stop_reason == "tool_calls"


async def test_responses_delegates_and_preserves_tool_round(monkeypatch):
    history = [{"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "read", "arguments": "{}"}}]},
               {"role": "tool", "tool_call_id": "c1", "content": ""}]
    call = AsyncMock(return_value={"status": "completed", "output": [
        {"type": "message", "content": [{"type": "output_text", "text": "ok"}]},
        {"type": "function_call", "call_id": "c2", "name": "ls", "arguments": "{}"},
    ]})
    monkeypatch.setattr(transport.litellm, "aresponses", call)
    reply = await adapter(api_style="responses").complete(history, [])
    assert call.await_args.kwargs["input"] == [
        {"type": "function_call", "call_id": "c1", "name": "read", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c1", "output": ""},
    ]
    assert call.await_args.kwargs["max_output_tokens"] == 512
    assert reply.content == "ok" and reply.tool_calls[0]["id"] == "c2"
    assert _responses_input(history)[1]["output"] == ""


@pytest.mark.parametrize("terminal", [None, "response.incomplete"])
async def test_responses_stream_partial_text_never_becomes_successful_call(monkeypatch, terminal):
    async def stream():
        yield SimpleNamespace(model_dump=lambda **_: {"type": "response.output_text.delta", "delta": "partial"})
        if terminal:
            yield {"type": terminal, "response": {"status": "incomplete", "output": [
                {"type": "function_call", "call_id": "c1", "name": "ls", "arguments": "{}"}
            ]}}
    monkeypatch.setattr(transport.litellm, "aresponses", AsyncMock(return_value=stream()))
    reply = await adapter(api_style="responses").complete([], [], on_text_delta=AsyncMock())
    assert reply.content == "partial" and reply.truncated
    assert all(call.get("argument_error") for call in reply.tool_calls)


def test_incomplete_reply_cannot_produce_valid_tool_call():
    reply = _responses_reply({"status": "incomplete", "output": [
        {"type": "function_call", "call_id": "c1", "name": "ls", "arguments": "{}"}
    ]})
    assert reply.truncated and reply.tool_calls[0]["argument_error"]


async def test_loopback_proxy_requires_bypass(monkeypatch):
    monkeypatch.setattr(transport, "getproxies_environment", lambda: {"http": "http://proxy.test:80"})
    local = LiteLLMTransport(provider="openai", model="fixture", base_url="http://127.0.0.1:8000/v1", api_key="test")
    with pytest.raises(ValueError, match="NO_PROXY"):
        await local.complete([], [])
    monkeypatch.setattr(transport, "getproxies_environment", lambda: {"http": "http://proxy.test:80", "no": "127.0.0.1"})
    monkeypatch.setattr(transport.litellm, "acompletion", AsyncMock(return_value={
        "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]
    }))
    assert (await local.complete([], [])).content == "ok"
