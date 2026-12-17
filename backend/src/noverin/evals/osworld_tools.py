"""Run public OSWorld tasks through Noverin's normal Application and AgentRuntime.

Only typed VM UI actions are exposed. No host shell, host file tools, or grader
access is available to the model in this evaluation profile.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import math
import re
import tempfile
import time
import shutil
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

from ..application import Application
from ..api.settings import ExecutionSettings
from ..config import Settings
from ..harness.context.manager import TokenEstimator
from ..harness.context.vision import attach_desktop_screenshot
from ..llm.client import ModelClient
from ..util import now
from ..harness.policy import RuntimePolicyError
from ..harness.tools import ToolDispatcher
from ..harness.tools.dispatcher import ToolOutcomeUnknown
from .metrics import execute_task
from .osworld_remote_worker import verified_step
from .react import execute_react
from .swebench_worker import EvaluationSecrets

OBSERVE = "osworld_observe"
ZOOM = "osworld_zoom"
# Use the normal Context image projection in both evaluation methods.
attach_osworld_screenshot = partial(
    attach_desktop_screenshot,
    screenshot_tool_name=(OBSERVE, ZOOM),
    strict_budget=True,
    allow_deepseek=True,
    caption="Requested desktop observation at native resolution. Full-screen coordinates apply unless a crop origin is given.",
)
OUTPUT_TOKENS = 8_192
CONTEXT_WINDOW = 1_000_000


def episode_model_config(settings: Settings) -> dict:
    config = {"max_output_tokens": OUTPUT_TOKENS}
    if settings.provider == "deepseek":
        config["reasoning_effort"] = "low"
    return config
FINISH = "osworld_finish"
ASK_USER = "osworld_ask_user"
logger = logging.getLogger(__name__)


class OSWorldObservationError(RuntimeError):
    """The VM did not provide a usable initial observation."""


def _definition(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description, "parameters": {
            "type": "object", "properties": properties, "required": required, "additionalProperties": False,
        },
    }}


_COORD = {"type": "integer", "minimum": 0, "maximum": 10000}
_KEY = {"type": "string", "minLength": 1, "maxLength": 32}
_XY = {"x": _COORD, "y": _COORD}
TOOLS = [
    _definition(OBSERVE, "Capture and inspect the current full desktop. Recent requested images may remain in context; call this when fresh visual information is needed.", {}, []),
    _definition(ZOOM, "Inspect a region of the last captured desktop at native resolution. Add the returned origin to crop coordinates.",
                {**_XY, "width": _COORD, "height": _COORD}, ["x", "y", "width", "height"]),
    _definition("osworld_click", "Click a pixel coordinate in the VM screenshot.",
                {**_XY, "button": {"enum": ["left", "right", "middle"]},
                 "clicks": {"type": "integer", "minimum": 1, "maximum": 3}}, ["x", "y"]),
    _definition("osworld_move", "Move the mouse in the VM.", _XY, ["x", "y"]),
    _definition("osworld_drag", "Drag the mouse from its current position to a coordinate.", _XY, ["x", "y"]),
    _definition("osworld_scroll", "Scroll vertically, positive up and negative down.",
                {"amount": {"type": "integer", "minimum": -20, "maximum": 20}}, ["amount"]),
    _definition("osworld_hscroll", "Scroll horizontally, positive right and negative left.",
                {"amount": {"type": "integer", "minimum": -20, "maximum": 20}}, ["amount"]),
    _definition("osworld_type", "Type ASCII text in the focused VM control.",
                {"text": {"type": "string", "maxLength": 4000, "pattern": r"^[ -~\t\n]*$"}}, ["text"]),
    _definition("osworld_press", "Press a keyboard key in the VM.", {"key": _KEY}, ["key"]),
    _definition("osworld_hotkey", "Press a keyboard combination in the VM.",
                {"keys": {"type": "array", "items": _KEY, "minItems": 1, "maxItems": 4}}, ["keys"]),
    _definition("osworld_wait", "Wait for the VM UI to settle.", {}, []),
    _definition(FINISH, "Finish the task, or report that it is impossible.",
                {"status": {"enum": ["done", "fail"]}}, ["status"]),
]
USER_SIMULATOR_TOOL = _definition(
    ASK_USER, "Ask the official OSWorld user simulator a clarification about this task.",
    {"question": {"type": "string", "minLength": 1, "maxLength": 2000}}, ["question"],
)


def action_command(name: str, arguments: dict) -> str:
    """Generate a single restricted PyAutoGUI call, never execute model-supplied code."""
    if name == "osworld_click":
        return (f"pyautogui.click({int(arguments['x'])}, {int(arguments['y'])}, "
                f"clicks={int(arguments.get('clicks', 1))}, button={arguments.get('button', 'left')!r})")
    if name in {"osworld_move", "osworld_drag"}:
        method = "moveTo" if name == "osworld_move" else "dragTo"
        return f"pyautogui.{method}({int(arguments['x'])}, {int(arguments['y'])}, duration=0.5)"
    if name in {"osworld_scroll", "osworld_hscroll"}:
        method = "hscroll" if name == "osworld_hscroll" else "scroll"
        return f"pyautogui.{method}({int(arguments['amount'])})"
    if name == "osworld_type":
        return f"pyautogui.write({str(arguments['text'])!r}, interval=0.01)"
    if name == "osworld_press":
        return f"pyautogui.press({str(arguments['key'])!r})"
    if name == "osworld_hotkey":
        keys = ", ".join(repr(str(key)) for key in arguments["keys"])
        return f"pyautogui.hotkey({keys})"
    if name == "osworld_wait":
        return "WAIT"
    if name == FINISH:
        return {"done": "DONE", "fail": "FAIL"}[arguments["status"]]
    raise ValueError(f"Unknown OSWorld action: {name}")


def log_arguments(arguments: dict) -> str:
    """Log GUI coordinates and keys, not typed content or simulator questions."""
    safe = {
        key: value for key, value in arguments.items()
        if key in {"x", "y", "width", "height", "clicks", "button", "amount", "key", "keys", "status"}
    }
    for key in ("text", "question"):
        if isinstance(arguments.get(key), str):
            safe[f"{key}_chars"] = len(arguments[key])
    return json.dumps(safe, ensure_ascii=True, separators=(",", ":"))


class OSWorldTools:
    def __init__(self, env: Any, observation: dict, data_dir: Path, max_actions: int, *, ask_user=None):
        self.env, self.observation, self.data_dir = env, observation, data_dir
        self.max_actions = max_actions
        self.actions = 0
        self.done = False
        self.uncertain = False
        self.ask_user = ask_user
        self.simulator_failed = False
        self.frame: dict[str, Any] | None = None
        self.instance_id = "-"
        self.log_step = 0
        self.phase = 1
        self.attempt_id = "-"
        self.run_id = None
        self.visual_reports: list[dict[str, Any]] = []
        self._pending_visual: list[dict[str, Any]] = []
        self._step_started: float | None = None
        self._vm_seconds: float | None = None
        self._capture_seconds: float | None = None
        self.frames = self.changed_actions = self.unchanged_actions = 0
        self.definitions = [*TOOLS, USER_SIMULATOR_TOOL] if ask_user is not None else TOOLS
        self.activated_tools = {item["function"]["name"] for item in self.definitions}

    def tool_definitions(self, mode: str) -> tuple[list[dict], list[dict]]:
        return (self.definitions, []) if mode == "normal" else ([], [])

    def freeze(self, mode: str) -> tuple[list[dict], list[dict]]:
        return self.tool_definitions(mode)

    def _capture(self, observation: dict) -> dict:
        from PIL import Image

        screenshot = observation.get("screenshot")
        if not isinstance(screenshot, bytes) or not screenshot:
            raise ValueError("OSWorld did not return screenshot bytes")
        with Image.open(io.BytesIO(screenshot)) as image:
            width, height = image.size
            digest = hashlib.sha256(f"{width}x{height}:".encode() + image.convert("RGB").tobytes()).hexdigest()
            ref = digest[:32]
            path = self.data_dir / "screenshots" / f"{ref}.png"
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                image.save(path, format="PNG")
        self.frames += 1
        self.frame = {"screenshot_ref": ref, "screen_sha256": digest, "width": width, "height": height}
        return self.frame

    def log_visual(self, report: dict) -> None:
        self._pending_visual.append(report)
        if report.get("reason") == "strict_token_budget":
            self.flush_visual(self.log_step + 1)

    def flush_visual(self, step: int) -> None:
        for report in self._pending_visual:
            self.visual_reports.append({"step": step, "phase": self.phase,
                                        "event_time": now(), **report})
            print(f"[{self.instance_id} phase={self.phase} step={step}] Visual | "
                  f"{json.dumps(report, ensure_ascii=True, separators=(',', ':'))}", flush=True)
        self._pending_visual.clear()

    def finish_step(self, end: float | None = None) -> None:
        if self._step_started is not None:
            elapsed = (time.perf_counter() if end is None else end) - self._step_started
            print(f"[{self.instance_id} step={self.log_step}] step_elapsed={elapsed:.3f}s "
                  f"phase={self.phase} attempt={self.attempt_id}", flush=True)
            self._step_started = None

    def log_event(self, kind: str, step: int, data: dict) -> None:
        self.run_id = data.get("run_id") or self.run_id
        prefix = f"[{self.instance_id} phase={self.phase} step={step} run={self.run_id}]"
        if kind == "assistant_message":
            message = data.get("message") or {}
            calls = message.get("tool_calls") or []
            usage = data.get("usage") or {}
            stop = data.get("model_stop_reason")
            truncated = stop in {"length", "max_tokens", "model_context_window_exceeded",
                                 "incomplete", "stream_interrupted"}
            print(f"{prefix} Model Response | stop_reason={stop} truncated={truncated} "
                  f"tool_calls={len(calls)} tools={json.dumps([c.get('name') for c in calls])} "
                  f"call_ids={json.dumps([c.get('id') for c in calls])} "
                  f"argument_errors={sum(bool(c.get('argument_error')) for c in calls)} "
                  f"content_chars={len(message.get('content') or '')} "
                  f"reasoning_chars={len(message.get('reasoning') or '')} "
                  f"cached_input_tokens={usage.get('cached_input_tokens')} "
                  f"uncached_input_tokens={usage.get('uncached_input_tokens')}", flush=True)
        elif kind == "tool_result":
            result = data.get("tool_result") or {}
            print(f"{prefix} Tool Result | call_id={result.get('tool_call_id')} "
                  f"success={result.get('success')} outcome={result.get('outcome', 'returned')} "
                  f"duration_ms={result.get('duration_ms')} "
                  f"has_error={bool(result.get('error'))}", flush=True)
        elif kind.startswith("run_budget_"):
            print(f"{prefix} Policy | trigger={kind}", flush=True)

    def log_context(self, step: int, context: dict, seconds: float) -> None:
        started = time.perf_counter() - seconds
        self.finish_step(started)
        self._step_started = started
        self.log_step = step
        self.flush_visual(step)
        print(
            f"[{self.instance_id} step={step}] Context | prepare={seconds * 1000:.1f}ms "
            f"input_est={context.get('prepared_input_tokens')} "
            f"image_tokens_est={context.get('image_tokens_estimated', 0)} "
            f"compacted={context.get('compacted', False)} "
            f"compaction_stage={context.get('compaction_stage', 'none')} "
            f"dropped_messages={context.get('dropped_messages', 0)}",
            flush=True,
        )

    def _capture_timed(self, observation: dict) -> dict:
        started = time.perf_counter()
        try:
            return self._capture(observation)
        finally:
            self._capture_seconds = time.perf_counter() - started

    async def execute(self, run_id: str, name: str, arguments: dict, call_id: str, *, mode: str) -> str:
        started = time.perf_counter()
        self._vm_seconds = self._capture_seconds = None
        self.run_id = run_id
        label = f"[{self.instance_id} step={self.log_step}] GUI {name}"
        params = log_arguments(arguments)
        before = (self.frame or {}).get("screenshot_ref")
        print(f"{label} started | args={params} phase={self.phase} run={run_id} "
              f"call_id={call_id} before_screen={before}", flush=True)
        try:
            result = await self._execute(name, arguments, mode)
        except BaseException as exc:
            print(f"{label} stopped | error={type(exc).__name__} "
                  f"elapsed={time.perf_counter() - started:.3f}s "
                  f"call_id={call_id} uncertain={self.uncertain} vm_rpc={self._vm_seconds} "
                  f"capture={self._capture_seconds}", flush=True)
            raise
        payload = json.loads(result)
        fields = [f"call_id={call_id}", f"before_screen={before}",
                  f"after_screen={(self.frame or {}).get('screenshot_ref')}"]
        if self._vm_seconds is not None:
            fields.append(f"vm_rpc={self._vm_seconds:.3f}s")
        if self._capture_seconds is not None:
            fields.append(f"capture={self._capture_seconds:.3f}s")
        for key in ("screen_changed", "done", "actions", "remaining_actions", "width", "height", "origin"):
            if key in payload:
                fields.append(f"{key}={payload[key]}")
        if "screenshot_ref" in payload:
            fields.append(f"screenshot={payload['screenshot_ref']}")
        print(f"{label} completed | elapsed={time.perf_counter() - started:.3f}s "
              f"{' '.join(fields)}", flush=True)
        return result

    async def _execute(self, name: str, arguments: dict, mode: str) -> str:
        if mode != "normal" or name not in self.activated_tools:
            raise PermissionError("Only OSWorld VM UI tools are available")
        if self.done or self.uncertain:
            raise RuntimeError("The OSWorld episode has ended or an action outcome is unknown")
        if name == ZOOM:
            from PIL import Image

            frame = self.frame or self._capture(self.observation)
            x, y, width, height = (arguments[key] for key in ("x", "y", "width", "height"))
            if not (0 <= x < x + width <= frame["width"] and 0 <= y < y + height <= frame["height"]):
                raise ValueError("Zoom rectangle must fit inside the current full screenshot")
            directory = self.data_dir / "screenshots"
            ref = hashlib.sha256(f"{frame['screenshot_ref']}:{x}:{y}:{width}:{height}".encode()).hexdigest()[:32]
            with Image.open(directory / f"{frame['screenshot_ref']}.png") as image:
                image.crop((x, y, x + width, y + height)).save(directory / f"{ref}.png")
            return json.dumps({"screenshot_ref": ref, "width": width, "height": height, "origin": [x, y]})
        if name == OBSERVE:
            try:
                self.observation = await self._call_vm(self.env.observe if hasattr(self.env, "observe") else self.env._get_obs)
                return json.dumps(self._capture_timed(self.observation))
            except Exception as exc:
                self.uncertain = True
                raise ToolOutcomeUnknown(f"OSWorld screen refresh failed: {type(exc).__name__}") from exc
        if name == ASK_USER:
            question = arguments["question"].strip()
            if not question:
                raise ValueError("A question is required")
            try:
                answer = await self._call_vm(self.ask_user, question)
                if not isinstance(answer, str) or not answer.strip():
                    raise ValueError("Empty simulator response")
            except Exception as exc:
                self.simulator_failed = True
                logger.warning("Official OSWorld user simulator failed: %s", type(exc).__name__)
                raise RuntimeError("Official OSWorld user simulator failed") from exc
            return json.dumps({"answer": answer}, ensure_ascii=False)
        if name in {"osworld_click", "osworld_move", "osworld_drag"} and self.frame:
            if arguments["x"] >= self.frame["width"] or arguments["y"] >= self.frame["height"]:
                raise ValueError("Coordinates are outside the current screenshot")
        if self.actions >= self.max_actions and name != FINISH:
            raise RuntimeError("OSWorld action budget exhausted; call osworld_finish")
        command = action_command(name, arguments)
        self.actions += name != FINISH
        previous = self.frame
        try:
            if hasattr(self.env, "observe"):
                result = await self._call_vm(self.env.step, command)
            else:
                result = await self._call_vm(verified_step, self.env, command)
            self.observation, _, self.done, _ = result
            frame = self._capture_timed(self.observation)
        except Exception as exc:
            self.uncertain = True
            raise ToolOutcomeUnknown(f"OSWorld action outcome unknown: {type(exc).__name__}") from exc
        changed = None if previous is None else frame["screen_sha256"] != previous["screen_sha256"]
        if name != FINISH and changed is not None:
            self.changed_actions += changed
            self.unchanged_actions += not changed
        return json.dumps({**frame, "screen_changed": changed, "done": bool(self.done), "actions": self.actions,
                           "remaining_actions": self.max_actions - self.actions})

    async def _call_vm(self, call, *values):
        started = time.perf_counter()
        task = asyncio.create_task(asyncio.to_thread(call, *values))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # The agent budget can expire during an RPC. Wait for its bounded response
            # before grading or resetting the same VM.
            result, = await asyncio.gather(task, return_exceptions=True)
            self.uncertain = isinstance(result, BaseException)
            raise
        finally:
            self._vm_seconds = time.perf_counter() - started


class OSWorldApplication(Application):
    """Replace only the tool boundary; use the production Run lifecycle and context."""

    _stop_on_repeated_tool_calls = False
    _attach_run_screenshot = staticmethod(attach_osworld_screenshot)

    def __init__(self, settings: Settings, tools: OSWorldTools):
        super().__init__(settings, secret_store=EvaluationSecrets(settings))
        self.osworld_tools = tools
        self._attach_run_screenshot = partial(attach_osworld_screenshot, diagnostics=tools.log_visual)

    async def _event(self, run: dict[str, Any], kind: str, **data: Any) -> dict[str, Any]:
        event = await super()._event(run, kind, **data)
        self.osworld_tools.run_id = run["id"]
        if kind == "context_prepared":
            self.osworld_tools.log_context(data["step"], data["context"], data["context_prepare_seconds"])
        self.osworld_tools.log_event(kind, data.get("step", 0), data)
        return event

    def _tool_episode_ended(self):
        if self.osworld_tools.uncertain:
            raise RuntimePolicyError("OSWorld desktop state could not be confirmed", stop_reason="tool_outcome_unknown")
        return self.osworld_tools.done

    async def _run_runtime(self, run, model_config, recovery_state, resources, deadline):
        config = {**model_config, **episode_model_config(self.settings)}
        _, config["max_output_tokens"] = self.context_manager.model_limits(
            config["provider"], config["model"], config.get("context_window"),
        )
        try:
            return await super()._run_runtime(run, config, recovery_state, resources, deadline)
        except RuntimePolicyError as exc:
            match = re.search(r"failed in (\d+) consecutive tool rounds", str(exc))
            print(f"[{self.osworld_tools.instance_id} phase={self.osworld_tools.phase} "
                  f"step={self.osworld_tools.log_step}] Policy | trigger={exc.stop_reason} "
                  f"repeat_count={match.group(1) if match else None} decision=stop", flush=True)
            raise
        finally:
            self.osworld_tools.finish_step()
            self.osworld_tools.flush_visual(self.osworld_tools.log_step + 1)

    async def _prepare_run_tools(self, run, workspace, workspace_identity, recovery_state, resources):
        if recovery_state is not None:
            raise RuntimeError("OSWorld episodes cannot resume after VM reset")
        return ToolDispatcher(self.osworld_tools, self.tool_executions.begin, self.tool_executions.finish)


async def execute_episode(env: Any, observation: dict, instance_id: str, instruction: str,
                          max_actions: int, export_trace: bool, method: str = "noverin", ablation: str = "full",
                          timeout_seconds: float = 1800, ask_user=None,
                          context_window_override: int | None = None,
                          replay_dir: Path | None = None, phase: int = 1,
                          attempt_id: str = "-") -> tuple[dict, bool]:
    """Run one OSWorld 2.1 phase through the Noverin Application."""
    # Windows can briefly retain SQLite handles after the application shuts down.
    # A failure to remove a temporary file must not discard completed metrics or grading.
    with tempfile.TemporaryDirectory(prefix="noverin-osworld-", ignore_cleanup_errors=True) as directory:
        root = Path(directory)
        steps = max_actions * 2 + 8
        settings = replace(
            Settings(), ablation=ablation, data_dir=root / "data", workspace_dir=root / "workspace",
            user_skills_dir=root / "skills", computer_enabled=False,
            benchmark_container=False, max_steps=steps,
            run_warning_model_calls=steps, run_finalization_model_calls=steps + 2,
            run_hard_model_calls=steps + 4,
        )
        tools = OSWorldTools(env, observation, settings.data_dir, max_actions, ask_user=ask_user)
        tools.instance_id = instance_id
        tools.phase, tools.attempt_id = phase, attempt_id
        model_config = episode_model_config(settings)
        try:
            first_frame = tools._capture(observation)
        except (OSError, ValueError) as exc:
            raise OSWorldObservationError("VM reset did not produce a usable desktop screenshot") from exc
        print(f"[{instance_id} phase={phase}] Task Start | method={method} "
              f"model={settings.model} attempt={attempt_id} max_actions={max_actions} "
              f"timeout={timeout_seconds:.2f}s initial_screen={first_frame['screenshot_ref']}", flush=True)
        prompt = instruction + (
            "\nUse only the provided OSWorld VM tools. Start by calling osworld_observe to see the desktop. "
            "Only explicit osworld_observe or osworld_zoom calls add new images; other actions do not. "
            "Recent requested images remain visible in chronological order within the image budget. "
            "The newest screenshot may be stale after actions; reobserve when necessary. "
            "You may execute known clicks, typing and hotkeys without another screenshot. "
            "Observe again before uncertain actions, after relevant screen changes and before declaring success. "
            "Put osworld_observe or osworld_zoom last in a tool batch so its image is current. "
            "Finish with osworld_finish. "
            "Do not use a terminal or access benchmark evaluation artifacts."
        )
        if method == "react":
            estimator = TokenEstimator()
            metrics, trace = await execute_react(
                settings, tools, instance_id, prompt,
                prepare_image=partial(
                    attach_osworld_screenshot, data_dir=settings.data_dir, provider=settings.provider,
                    api_style=None, estimator=estimator, diagnostics=tools.log_visual,
                ),
                tool_episode_ended=lambda: tools.done,
                model=ModelClient(settings, model_config),
                output_reserve=OUTPUT_TOKENS,
                timeout_seconds=timeout_seconds, context_window_override=context_window_override,
                context_observer=tools.log_context, event_observer=tools.log_event,
                finish_observer=tools.finish_step,
            )
            tools.flush_visual(tools.log_step + 1)
        elif method == "noverin":
            app = OSWorldApplication(settings, tools)
            app.context_manager.reserve_tokens = OUTPUT_TOKENS
            try:
                await app.start()
                # Keep the deadline scoped to this temporary episode conversation.
                # An application-scope update replaces all saved execution overrides.
                async def set_episode_deadline(conversation):
                    await app.setting_service.update(
                        ExecutionSettings(
                            timeout_seconds=math.ceil(timeout_seconds),
                            context_window=context_window_override,
                        ),
                        conversation_id=conversation["id"],
                    )

                metrics, trace = await execute_task(
                    app, instance_id, prompt, before_send=set_episode_deadline,
                )
            finally:
                try:
                    await app.close()
                finally:
                    await app.db.engine.dispose()
        else:
            raise ValueError(f"Unknown evaluation method: {method}")
        metrics.update(method=method, ablation=ablation)
        print(f"[{instance_id} phase={phase} step={tools.log_step}] Policy/End | "
              f"status={metrics.get('status')} stop_reason={metrics.get('stop_reason')}", flush=True)
        if export_trace:
            metrics["visual_diagnostics"] = tools.visual_reports
        if export_trace and replay_dir is not None:
            try:
                shutil.copytree(settings.data_dir / "screenshots", replay_dir)
            except OSError as exc:
                metrics["screenshot_export_error"] = type(exc).__name__
        metrics["actions"] = tools.actions
        metrics["desktop_observations"] = {
            "frames": tools.frames, "changed_actions": tools.changed_actions,
            "unchanged_actions": tools.unchanged_actions,
            "initial_frame": first_frame,
        }
        if tools.simulator_failed:
            metrics["simulator_error"] = True
        errors = [str(metrics.get("error") or "")]
        for event in (trace or {}).get("events", []):
            if event.get("type") == "agent_failed" and isinstance(event.get("error"), dict):
                errors.append(str(event["error"].get("message", "")))
        for error in errors:
            if match := re.search(r"Model provider (returned HTTP (?:\d{3}|unknown)|request timed out|network error)", error):
                metrics["provider_error"] = match.group(0)
                if not (metrics.get("usage") or {}).get("total_tokens"):
                    metrics["usage"] = None
                break
        if export_trace:
            metrics["trace"] = trace
        return metrics, tools.uncertain
