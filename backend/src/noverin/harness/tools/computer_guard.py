from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from ..policy import RuntimePolicyError
from .desktop import DESKTOP_PREFIX, DESKTOP_READ_ONLY, desktop_error_code, desktop_tool


@dataclass
class _RunState:
    last_failure: str | None = None
    repeated_failures: int = 0
    last_observation: str | None = None
    unchanged_after_actions: int = 0
    action_since_observe: bool = False
    unverified_actions: int = 0
    failed_writes: int = 0


class ComputerStagnationGuard:
    """连续失败或操作后画面不变时停止桌面自动化，避免无效循环。"""

    def __init__(self, *, failure_limit: int = 3, stagnation_limit: int = 3) -> None:
        self.failure_limit = failure_limit
        self.stagnation_limit = stagnation_limit
        self._states: dict[str, _RunState] = {}

    def record(
        self,
        *,
        run_id: str,
        tool_name: str,
        success: bool,
        output: str,
        error: str | None,
        uncertain: bool = False,
    ) -> None:
        if not (tool_name.startswith("computer_") or desktop_tool(tool_name)):
            return
        state = self._states.setdefault(run_id, _RunState())
        read_only = tool_name.removeprefix(DESKTOP_PREFIX) in DESKTOP_READ_ONLY or tool_name == "computer_observe"
        if uncertain and not read_only:
            state.action_since_observe = True
            state.unverified_actions += 1
            if state.unverified_actions >= self.failure_limit:
                raise RuntimePolicyError(
                    "Several desktop actions could not be verified. Inspect the application before continuing.",
                    stop_reason="computer_stagnation",
                )
            return
        if not success:
            code = self._failure_code(output, error)
            state.repeated_failures = state.repeated_failures + 1 if code == state.last_failure else 1
            state.last_failure = code
            if state.repeated_failures >= self.failure_limit:
                raise RuntimePolicyError(
                    f"Computer actions halted after repeated {code} failures; observe or change strategy.",
                    stop_reason="computer_stagnation",
                )
            if not read_only:
                state.failed_writes += 1
                if state.failed_writes >= self.failure_limit:
                    raise RuntimePolicyError(
                        "Several desktop writes failed. Inspect the application before continuing.",
                        stop_reason="computer_stagnation",
                    )
            return
        is_observe = tool_name in {"computer_observe", DESKTOP_PREFIX + "desktop_snapshot"}
        if not is_observe:
            if not read_only:
                state.last_failure = None
                state.repeated_failures = 0
                state.unverified_actions = 0
                state.failed_writes = 0
                state.action_since_observe = True
            return
        fingerprint = self._observation_fingerprint(output)
        if fingerprint is None:
            return
        # 只有执行动作后画面仍相同才算停滞；连续观察本身不计入。
        if fingerprint != state.last_observation:
            state.unchanged_after_actions = 0
            if state.last_observation is not None:
                state.unverified_actions = 0
        elif state.action_since_observe:
            state.unchanged_after_actions += 1
        state.action_since_observe = False
        state.last_observation = fingerprint
        if state.unchanged_after_actions >= self.stagnation_limit:
            raise RuntimePolicyError(
                "Computer actions halted because fresh observations did not change.",
                stop_reason="computer_stagnation",
            )

    def clear(self, run_id: str) -> None:
        self._states.pop(run_id, None)

    @staticmethod
    def _failure_code(output: str, error: str | None) -> str:
        try:
            payload = json.loads(output)
        except (TypeError, ValueError):
            payload = None
        if code := desktop_error_code(payload):
            return code.lower()
        value = (error or "computer_error").split(":", 1)[0].strip().lower()
        return value or "computer_error"

    @staticmethod
    def _observation_fingerprint(raw: str) -> str | None:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return None
        structured = payload.get("structuredContent")
        if isinstance(structured, dict) and isinstance(structured.get("data"), dict):
            data = structured["data"]
            if data.get("present") is False:
                return None
            def without_refs(value):
                if isinstance(value, dict):
                    return {key: without_refs(item) for key, item in value.items()
                            if key not in {"ref_id", "snapshot_id"}}
                if isinstance(value, list):
                    return [without_refs(item) for item in value]
                return value
            stable = without_refs({
                "app": data.get("app"), "window": data.get("window"), "tree": data.get("tree"),
            })
        else:
            # Historical Computer Helper traces still use this shape.
            stable = {
                "active_app": payload.get("active_app"),
                "windows": payload.get("windows"),
                "elements": payload.get("elements"),
            }
        encoded = json.dumps(stable, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode()).hexdigest()
