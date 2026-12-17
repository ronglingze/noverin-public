"""Run-local speculative compaction; only the request boundary can apply it."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from time import monotonic

from .compaction import DEFAULT_COMPACTION_POLICY, CompactionPolicy
from .manager import ContextDecision, ContextManager, Summarizer


class BackgroundCompaction:
    """Prepare one candidate without mutating the live history or checkpoint."""

    def __init__(self, manager: ContextManager, policy: CompactionPolicy = DEFAULT_COMPACTION_POLICY):
        self.manager = manager
        self.policy = policy
        self.applied_stage: str | None = None
        self._snapshot: list[dict] = []
        self._task: asyncio.Task[ContextDecision] | None = None

    def start(
        self, messages: list[dict], *, provider: str, model: str, overhead: int,
        summarizer: Summarizer | None, configured_window: int | None,
    ) -> bool:
        if not self.policy.enabled or not self.policy.asynchronous or self._task is not None or summarizer is None:
            return False
        window, reserve = self.manager.model_limits(provider, model, configured_window)
        if self.manager.estimator.count_messages(messages) + overhead <= (window - reserve) * self.policy.background_percent // 100:
            return False
        self._snapshot = deepcopy(messages)
        self._task = asyncio.create_task(self.manager.prepare_step_context(
            messages=self._snapshot, provider=provider, model=model, tool_schema_tokens=overhead,
            summarizer=summarizer, configured_window=configured_window, early_compaction=True, policy=self.policy,
        ))
        return True

    async def take(self, messages: list[dict], *, wait: bool) -> tuple[list[dict], bool, int]:
        """Merge a verified candidate with newly appended messages, or keep the original."""
        self.applied_stage = None
        task = self._task
        if task is None:
            return messages, False, 0
        boundary = len(self._snapshot)
        suffix = messages[boundary:]
        # Reject changed history and a new user turn, including in-place message edits.
        if messages[:boundary] != self._snapshot or any(item.get("role") == "user" for item in suffix):
            await self.close()
            return messages, False, 0
        if not task.done() and not wait:
            return messages, False, 0
        started = monotonic()
        try:
            decision = await task
        except Exception:
            return messages, False, int((monotonic() - started) * 1000)
        finally:
            self._task = None
            self._snapshot = []
        candidate = [*decision.messages, *suffix]
        elapsed = int((monotonic() - started) * 1000)
        if (not decision.summary_updated or not decision.summary_validated
                or self.manager.estimator.count_messages(candidate) >= self.manager.estimator.count_messages(messages)):
            return messages, False, elapsed
        self.applied_stage = decision.compaction_stage
        return candidate, True, elapsed

    async def close(self) -> None:
        """Cancel and drain the speculative task before the Run exits."""
        task, self._task = self._task, None
        self._snapshot = []
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
