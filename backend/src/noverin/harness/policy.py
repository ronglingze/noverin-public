from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any


class RuntimePolicyError(RuntimeError):
    def __init__(self, message: str, *, stop_reason: str) -> None:
        super().__init__(message)
        self.stop_reason = stop_reason


@dataclass(frozen=True)
class BudgetDecision:
    status: str
    reason: str | None
    chargeable_tokens: int
    model_calls: int

    @property
    def should_warn(self) -> bool:
        return self.status == "warning"

    @property
    def should_finalize(self) -> bool:
        return self.status == "finalizing"

    @property
    def exceeded(self) -> bool:
        return self.status == "exceeded"


@dataclass(frozen=True)
class RunBudgetConfig:
    warning_tokens: int = 0
    finalization_tokens: int = 0
    hard_tokens: int = 0
    warning_model_calls: int = 16
    finalization_model_calls: int = 20
    hard_model_calls: int = 24

    def __post_init__(self) -> None:
        thresholds = (self.warning_tokens, self.finalization_tokens, self.hard_tokens)
        active = [threshold for threshold in thresholds if threshold > 0]
        if min(thresholds) < 0 or active != sorted(active):
            raise ValueError("token budget thresholds must increase")
        if not (0 < self.warning_model_calls < self.finalization_model_calls < self.hard_model_calls):
            raise ValueError("model call budget thresholds must increase")


class RunBudget:
    """按累计 token 和模型调用次数分级预警、收尾与停止。"""

    def __init__(self, config: RunBudgetConfig | None = None) -> None:
        self.config = config or RunBudgetConfig()

    def evaluate(self, usage: dict[str, int], model_calls: int) -> BudgetDecision:
        tokens = int(usage.get("input_tokens", 0)) + int(usage.get("output_tokens", 0))
        token_limit = self.remaining_tokens(tokens) == 0
        if token_limit or model_calls >= self.config.hard_model_calls:
            reason = "tokens" if token_limit else "model_calls"
            return BudgetDecision("exceeded", reason, tokens, model_calls)
        token_finalization = 0 < self.config.finalization_tokens <= tokens
        if token_finalization or model_calls >= self.config.finalization_model_calls:
            reason = "tokens" if token_finalization else "model_calls"
            return BudgetDecision("finalizing", reason, tokens, model_calls)
        token_warning = 0 < self.config.warning_tokens <= tokens
        if token_warning or model_calls >= self.config.warning_model_calls:
            reason = "tokens" if token_warning else "model_calls"
            return BudgetDecision("warning", reason, tokens, model_calls)
        return BudgetDecision("normal", None, tokens, model_calls)

    def remaining_tokens(self, used: int) -> int | None:
        return max(0, self.config.hard_tokens - used) if self.config.hard_tokens else None

    def event_fields(self, decision: BudgetDecision) -> dict[str, Any]:
        return {
            "run_budget_status": decision.status,
            "run_budget_reason": decision.reason,
            "run_budget_chargeable_tokens": decision.chargeable_tokens,
            "run_budget_model_calls": decision.model_calls,
            "run_budget_warning_tokens": self.config.warning_tokens,
            "run_budget_finalization_tokens": self.config.finalization_tokens,
            "run_budget_hard_tokens": self.config.hard_tokens,
            "run_budget_warning_model_calls": self.config.warning_model_calls,
            "run_budget_finalization_model_calls": self.config.finalization_model_calls,
            "run_budget_hard_model_calls": self.config.hard_model_calls,
        }


class RepeatedToolCallGuard:
    """连续多轮发起相同工具调用时停止，防止 Agent 原地打转。"""

    def __init__(self, limit: int = 3) -> None:
        self.limit = limit
        self._last_signature: str | None = None
        self._count = 0
        self._failure_streaks: dict[tuple[str, str], int] = {}

    def record_failures(self, failures: set[tuple[str, str]]) -> None:
        # Compare outcomes across model steps, even when the model changes the arguments.
        self._failure_streaks = {failure: self._failure_streaks.get(failure, 0) + 1 for failure in failures}
        for (name, error), count in sorted(self._failure_streaks.items()):
            if count >= self.limit:
                raise RuntimePolicyError(
                    f"{name} failed in {count} consecutive tool rounds: {error}",
                    stop_reason="repeated_tool_failure",
                )

    def observe(self, calls: list[dict[str, Any]]) -> None:
        normalized: list[dict[str, Any]] = [
            {
                "name": str(call.get("name") or ""),
                "arguments": call.get("arguments") if isinstance(call.get("arguments"), dict) else {},
                "argument_error": call.get("argument_error"),
            }
            for call in calls
        ]
        encoded = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        signature = hashlib.sha256(encoded.encode()).hexdigest()
        if signature == self._last_signature:
            self._count += 1
        else:
            self._last_signature = signature
            self._count = 1
        if self._count >= self.limit:
            names = ", ".join(item["name"] for item in normalized) or "unknown"
            raise RuntimePolicyError(
                f"Repeated tool call loop detected: {names}",
                stop_reason="repeated_tool_call",
            )
