import json
import struct
from functools import partial
from unittest.mock import AsyncMock

import httpx
import pytest

from noverin.llm.types import ModelReply
from noverin.config import Settings
from noverin.llm.client import ModelClient
from noverin.harness.context.manager import ContextManager, TokenEstimator
from noverin.harness.context.request import prepare_request
from noverin.harness.context.vision import attach_desktop_screenshot


async def test_model_retries_transient_http_errors_and_reports_stream_failure(monkeypatch):
    request = httpx.Request("POST", "https://model.example.test")
    response = httpx.Response(503, request=request, stream=httpx.ByteStream(b"unavailable"))
    temporary = httpx.HTTPStatusError("temporary", request=request, response=response)
    model = ModelClient(Settings())
    expected = ModelReply("finished", None, [], {})
    monkeypatch.setattr("noverin.llm.client.asyncio.sleep", AsyncMock())
    complete = AsyncMock(side_effect=[temporary, expected])
    monkeypatch.setattr(model, "_complete_once", complete)
    assert await model.complete([]) == expected
    assert complete.await_count == 2

    complete.reset_mock(side_effect=True)
    complete.side_effect = temporary
    with pytest.raises(RuntimeError, match="HTTP 503"):
        await model.complete([])
    assert complete.await_count == 3


@pytest.mark.parametrize("provider,api_style,image_type", [
    ("openai", None, "image_url"),
    ("openai", "responses", "input_image"),
    ("anthropic", None, "image"),
])
def test_desktop_screenshot_attaches_only_to_outgoing_vision_request(tmp_path, provider, api_style, image_type):
    ref = "b" * 32
    folder = tmp_path / "screenshots"
    folder.mkdir()
    (folder / f"{ref}.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR" + struct.pack(">II", 800, 600) + b"fixture")
    history = [
        {"role": "assistant", "tool_calls": [{"id": "image-call", "function": {"name": "mcp__agent_desktop__desktop_screenshot", "arguments": "{}"}}]},
        {"role": "tool", "name": "mcp__agent_desktop__desktop_screenshot",
         "tool_call_id": "image-call",
         "content": json.dumps({"isError": False, "content": [], "screenshot_ref": ref})},
    ]
    prepare = partial(attach_desktop_screenshot, data_dir=tmp_path, provider=provider,
                      api_style=api_style, estimator=TokenEstimator())
    image, cost = prepare(history, 10_000)
    assert image["role"] == "user"
    assert image["content"][1]["type"] == image_type
    assert "base64" not in json.dumps(history)
    assert prepare(history, cost) == (image, cost)
    assert prepare(history, cost - 1) == (None, 0)
    assert prepare([*history, {"role": "assistant", "content": "Done."}], cost) == (image, cost)
    assert prepare([*history, {"role": "user", "content": "New task"}], cost) == (None, 0)


@pytest.mark.parametrize("reference", ["../../secret", "a" * 32])
def test_desktop_screenshot_rejects_nonhex_and_missing_image_refs(tmp_path, reference):
    history = [{"role": "tool", "name": "mcp__agent_desktop__desktop_screenshot",
                "content": json.dumps({"screenshot_ref": reference})}]
    assert attach_desktop_screenshot(
        history, 10_000, data_dir=tmp_path, provider="openai", api_style=None, estimator=TokenEstimator(),
    ) == (None, 0)


@pytest.mark.parametrize("window,with_schema,attached", [(3800, False, False), (4096, True, False), (4096, False, True)])
async def test_request_counts_images_and_keeps_them_out_of_persisted_messages(tmp_path, window, with_schema, attached):
    folder = tmp_path / "screenshots"
    folder.mkdir()
    ref = "c" * 32
    (folder / f"{ref}.png").write_bytes(
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR" + struct.pack(">II", 300, 200) + b"fixture",
    )
    manager = ContextManager(AsyncMock())
    messages = [
        {"role": "system", "content": "Observe."},
        {"role": "assistant", "content": ""},
        {"role": "tool", "name": "mcp__agent_desktop__desktop_screenshot",
         "content": json.dumps({"screenshot_ref": ref})},
    ]
    state, request, budget, image = await prepare_request(
        manager, messages, provider="openai", model_name="fixture", configured_window=window,
        tool_definitions=[{"function": {"name": "fixture", "description": " fixture" * 400}}] if with_schema else [],
        force_final=False, summarizer=AsyncMock(), initial_context=None,
        prepare_image=partial(attach_desktop_screenshot, data_dir=tmp_path, provider="openai",
                              api_style=None, estimator=manager.estimator),
    )
    assert bool(image) is attached
    assert state == request == messages
    assert budget["context_window"] == window
    assert budget["reserved_output_tokens"] == window // 4
    assert budget["prepared_input_tokens"] + budget["reserved_output_tokens"] <= window
    assert bool(budget["tool_schema_tokens_estimated"]) is with_schema
    assert (budget["prepared_input_tokens"] > manager.estimator.count_messages(request)
            + budget["tool_schema_tokens_estimated"]) is attached


async def test_model_client_prepares_transient_payload_without_changing_history(monkeypatch):
    from noverin.llm.transport import LiteLLMTransport

    reply = ModelReply("ok", None, [], {})
    provider_call = AsyncMock(return_value=reply)
    monkeypatch.setattr(LiteLLMTransport, "complete", provider_call)
    prepared = []

    def prepare(messages, provider, api_style):
        assert provider == "openai" and api_style is None
        prepared.append(True)
        return [*messages, {"role": "user", "content": "ephemeral"}]

    client = ModelClient(Settings(), {
        "provider": "openai", "model": "test", "api_key": "test",
        "base_url": "https://api.example.test",
    }, prepare_messages=prepare)
    original = [{"role": "user", "content": "hi"}]
    assert await client._complete_once(original, [], []) == reply
    assert original == [{"role": "user", "content": "hi"}]
    assert prepared == [True]
    assert provider_call.await_args.args[0][-1]["content"] == "ephemeral"


def test_visual_history_prunes_in_batches_and_prefers_newest(tmp_path):
    folder = tmp_path / "screenshots"
    folder.mkdir()
    refs = [f"{i:032x}" for i in range(12)]
    prepare = partial(attach_desktop_screenshot, data_dir=tmp_path, provider="openai",
                      api_style=None, estimator=TokenEstimator())
    history = [{"role": "user", "content": "Inspect desktop"}]

    def observe(ref):
        (folder / f"{ref}.png").write_bytes(
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR" + struct.pack(">II", 800, 600) + b"fixture",
        )
        history.extend([
            {"role": "assistant", "content": ""},
            {"role": "tool", "name": "mcp__agent_desktop__desktop_screenshot",
             "content": json.dumps({"screenshot_ref": ref})},
        ])

    def attached_refs(message):
        return [part["text"].split()[2] for part in message["content"] if part["type"] == "text"]

    for index, ref in enumerate(refs):
        observe(ref)
        message, cost = prepare(history, 100_000)
        dropped = 4 * max(0, (index + 1 - 4) // 4)
        assert attached_refs(message) == refs[dropped:index + 1]
        assert prepare(history, cost) == (message, cost)
    observe(refs[-1])
    message, _ = prepare(history, 100_000)
    assert attached_refs(message) == refs[-4:]
    newest, newest_cost = prepare(history, 4_000)
    assert attached_refs(newest) == refs[-1:]
    assert 2_833 <= newest_cost <= 4_000
    assert "base64" not in json.dumps(history)
    assert len(list(folder.glob("*.png"))) == len(refs)
