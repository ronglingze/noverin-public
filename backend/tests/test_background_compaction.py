import asyncio
from copy import deepcopy
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from noverin.harness.context.background import BackgroundCompaction
from noverin.harness.context.compaction import CompactionPolicy, RUN_SUMMARY, SUMMARY_SECTIONS
from noverin.harness.context.manager import ContextManager
from noverin.harness.context.request import prepare_request


def history():
    return [
        {"role": "system", "content": "System"},
        {"role": "user", "content": "Keep original files unless asked to edit."},
        *({"role": "assistant", "content": word * 3300} for word in (" a", " b", " c")),
    ]


SUMMARY = "\n".join(f"## {section}\nVerified note" for section in SUMMARY_SECTIONS)


def launch(background, messages, summarizer):
    return background.start(
        messages, provider="openai", model="test", overhead=0,
        summarizer=summarizer, configured_window=16000,
    )


async def test_background_overlaps_execution_and_preserves_appended_tool_round():
    manager = ContextManager(AsyncMock())
    background = BackgroundCompaction(manager)
    messages = history()
    snapshot = deepcopy(messages)
    started, release = asyncio.Event(), asyncio.Event()

    async def summarize(_source, _previous):
        started.set()
        await release.wait()
        return SUMMARY

    try:
        assert launch(background, messages, summarize)
        await asyncio.wait_for(started.wait(), timeout=5)
        assert not launch(background, messages, summarize)
        assert await background.take(messages, wait=False) == (messages, False, 0)
        suffix = [
            {"role": "assistant", "tool_calls": [
                {"id": "new", "type": "function", "function": {"name": "read", "arguments": "{}"}}
            ]},
            {"role": "tool", "name": "read", "tool_call_id": "new", "content": "new evidence"},
        ]
        release.set()
        candidate, applied, _ = await background.take([*messages, *suffix], wait=True)
        assert applied
        assert candidate[-2:] == suffix
        assert messages == snapshot
        assert messages[1] in candidate
        assert manager.estimator.count_messages(candidate) < manager.estimator.count_messages(messages)
    finally:
        await background.close()


async def test_background_discards_changed_history_and_drains_task():
    manager = ContextManager(AsyncMock())
    background = BackgroundCompaction(manager)
    messages = history()
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def summarize(_source, _previous):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    try:
        assert launch(background, messages, summarize)
        await asyncio.wait_for(started.wait(), timeout=5)
        messages[1]["content"] = "Changed user request"
        assert await background.take(messages, wait=True) == (messages, False, 0)
        assert cancelled.is_set()
    finally:
        await background.close()


async def test_background_invalid_summary_keeps_history():
    manager = ContextManager(AsyncMock())
    background = BackgroundCompaction(manager)
    messages = history()
    try:
        assert launch(background, messages, AsyncMock(return_value="invalid summary"))
        candidate, applied, _ = await background.take(messages, wait=True)
        assert not applied and candidate == messages
    finally:
        await background.close()


async def test_prepare_request_applies_background_and_reports_original_budget():
    manager = ContextManager(AsyncMock())
    background = BackgroundCompaction(manager)
    messages = history()
    summarizer = AsyncMock(return_value=SUMMARY)
    kwargs = dict(
        provider="openai", model_name="test", tool_definitions=[], force_final=False,
        summarizer=summarizer, initial_context=None, configured_window=16000, background=background,
    )
    try:
        state, _, first, _ = await prepare_request(manager, messages, **kwargs)
        assert first["background_compaction_started"]
        state.append({"role": "assistant", "content": " d" * 2000})
        original = manager.estimator.count_messages(state)
        _, _, second, _ = await prepare_request(manager, state, **kwargs)
        assert second["background_compaction_applied"]
        assert second["summary_updated"]
        assert second["compaction_stage"] == "background_summary"
        assert second["original_estimated_tokens"] == original
        assert second["prepared_input_tokens"] < original
        summarizer.assert_awaited_once()
    finally:
        await background.close()


async def test_background_close_cancels_pending_work():
    manager = ContextManager(AsyncMock())
    background = BackgroundCompaction(manager)
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def summarize(_source, _previous):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    assert launch(background, history(), summarize)
    await asyncio.wait_for(started.wait(), timeout=5)
    await background.close()
    assert cancelled.is_set()
    await background.close()


@pytest.mark.parametrize("strategy", ["rolling", "progressive", "hybrid"])
async def test_summary_strategies(strategy):
    manager = ContextManager(AsyncMock())
    previous = SUMMARY.replace("Verified note", "Earlier verified decision")
    messages = history()
    messages[0]["content"] += RUN_SUMMARY + previous
    messages.append({"role": "assistant", "content": " d" * 2000})
    summarize = AsyncMock(return_value=SUMMARY)
    result = await manager.prepare_step_context(
        messages=messages, provider="openai", model="test", configured_window=16000,
        summarizer=summarize, policy=CompactionPolicy(strategy=strategy),
    )
    assert result.summary_updated and messages[1] in result.messages
    summarize.assert_awaited_once()
    if strategy == "rolling":
        assert summarize.await_args.args[1] == previous
        assert result.messages[0]["content"] == "System" + RUN_SUMMARY + SUMMARY
    else:
        assert summarize.await_args.args[1] is None
        assert result.messages[0]["content"] == messages[0]["content"] + RUN_SUMMARY + SUMMARY


@pytest.mark.parametrize("strategy", ["progressive", "hybrid"])
async def test_summary_budget_exhaustion(strategy):
    manager = ContextManager(AsyncMock())
    previous = SUMMARY.replace("Verified note", " old" * 20)
    messages = history()
    messages[0]["content"] += RUN_SUMMARY + previous
    messages.append({"role": "assistant", "content": " d" * 1000})
    cap = manager.estimator.count_text(previous + RUN_SUMMARY) + 5
    policy = CompactionPolicy(strategy=strategy, compact_percent=80, summary_tokens=cap)
    summarize = AsyncMock(return_value=SUMMARY)
    result = await manager.prepare_step_context(
        messages=messages, provider="openai", model="test", configured_window=16000,
        summarizer=summarize, policy=policy,
    )
    if strategy == "progressive":
        assert not result.summary_updated and result.messages == messages
        summarize.assert_awaited_once()
    else:
        assert result.compaction_stage == "step_hybrid_merge"
        assert summarize.await_count == 2
        assert summarize.await_args_list[1].args[1] == previous
        assert result.messages[0]["content"] == "System" + RUN_SUMMARY + SUMMARY
    assert summarize.await_args_list[0].args[1] is None


async def test_background_progressive_preserves_previous_summary():
    manager = ContextManager(AsyncMock())
    policy = CompactionPolicy(strategy="progressive")
    background = BackgroundCompaction(manager, policy)
    messages = history()
    messages[0]["content"] += RUN_SUMMARY + SUMMARY
    summarize = AsyncMock(return_value=SUMMARY)
    try:
        assert launch(background, messages, summarize)
        candidate, applied, _ = await background.take(messages, wait=True)
        assert applied and background.applied_stage == "step_progressive"
        assert candidate[0]["content"] == messages[0]["content"] + RUN_SUMMARY + SUMMARY
        assert summarize.await_args.args[1] is None
        assert not launch(BackgroundCompaction(manager, replace(policy, asynchronous=False)), messages, summarize)
    finally:
        await background.close()


def test_compaction_policy_rejects_invalid_parameters():
    with pytest.raises(ValueError, match="thresholds"):
        CompactionPolicy(background_percent=95, compact_percent=90)
    with pytest.raises(ValueError, match="strategy"):
        CompactionPolicy(strategy="unknown")
    with pytest.raises(ValueError, match="budgets"):
        CompactionPolicy(summary_tokens=0)


def test_compaction_policy_uses_run_snapshot_and_ignores_unrelated_settings():
    policy = CompactionPolicy.from_snapshot({
        "context_strategy": "hybrid",
        "context_asynchronous": False,
        "context_background_percent": 65,
        "context_compact_percent": 85,
        "context_recent_tokens": 3000,
        "context_summary_tokens": 1024,
        "memory_enabled": False,
    })
    assert policy == CompactionPolicy(
        strategy="hybrid", asynchronous=False, background_percent=65,
        compact_percent=85, recent_tokens=3000, summary_tokens=1024,
    )
    manager = ContextManager(AsyncMock())
    assert manager._input_limits(10000, 2000, policy)[:2] == (8000, 6800)
