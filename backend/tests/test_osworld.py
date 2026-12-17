"""Offline tests for the OSWorld VM tool adapter and official grading."""

import ast
import asyncio
import hashlib
import io
import json
import sys
from argparse import Namespace
from datetime import datetime
from functools import partial
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image

from noverin.evals import osworld2
from noverin.evals.osworld_tools import OSWorldTools, action_command, attach_osworld_screenshot, log_arguments
from noverin.evals.osworld_remote_worker import verified_step
from noverin.api.protocol import ContextSnapshot
from noverin.harness.context.compaction import SUMMARY_SECTIONS
from noverin.harness.context.manager import ContextLimitError, ContextManager, TokenEstimator
from noverin.harness.context.request import prepare_request


def test_aws_entry_loads_environment_before_running(monkeypatch, tmp_path):
    import os
    from noverin.evals.registry import get_adapter

    for key in ("AWS_REGION", "AWS_SUBNET_ID", "AWS_SECURITY_GROUP_ID"):
        monkeypatch.delenv(key, raising=False)
    args = Namespace(osworld_root=tmp_path, ssh_host=None, provider_name="aws",
                     path_to_vm=None, region="us-east-1", max_new_tasks=None,
                     task_workers=1, api_concurrency=1)
    adapter = get_adapter("osworld2")
    with pytest.raises(ValueError, match="AWS_SUBNET_ID"):
        adapter.run(args)
    monkeypatch.setenv("AWS_SUBNET_ID", "subnet-test")
    monkeypatch.setenv("AWS_SECURITY_GROUP_ID", "sg-test")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    called = []
    monkeypatch.setattr(osworld2.OSWorld2Adapter, "run",
                        lambda _, options: called.append((options, os.environ["AWS_REGION"])))
    adapter.run(args)
    assert called == [(args, "us-east-1")]


def test_osworld_treats_text_as_data():
    text = "x'); print('injected') #"
    tree = ast.parse(action_command("osworld_type", {"text": text}))
    assert len(tree.body) == 1
    assert tree.body[0].value.args[0].value == text
    with pytest.raises(ValueError):
        action_command("exec_command", {"command": "pwd"})


async def test_osworld_action_limit_and_tool_boundary(tmp_path):
    env = MagicMock()
    env.step.return_value = (_screen("green"), 0, False, {})
    tools = OSWorldTools(env, _screen("white"), tmp_path, max_actions=1)
    await tools.execute("run", "osworld_click", {"x": 2, "y": 3}, "call", mode="normal")
    env.step.assert_called_once_with("pyautogui.click(2, 3, clicks=1, button='left')")
    with pytest.raises(RuntimeError, match="budget"):
        await tools.execute("run", "osworld_wait", {}, "next", mode="normal")
    with pytest.raises(PermissionError):
        await tools.execute("run", "exec_command", {}, "bad", mode="normal")
    env.step.return_value = (_screen("green"), 0, True, {})
    await tools.execute("run", "osworld_finish", {"status": "done"}, "finish", mode="normal")
    assert tools.done and tools.actions == 1


def _screen(color):
    stream = io.BytesIO()
    Image.new("RGB", (20, 20), color).save(stream, format="PNG")
    return {"screenshot": stream.getvalue()}


@pytest.mark.parametrize("method", ["noverin", "react"])
async def test_osworld_episode_sends_matched_deepseek_http_parameters(monkeypatch, method):
    import httpx
    from noverin.evals.osworld_tools import execute_episode

    monkeypatch.setenv("NOVERIN_PROVIDER", "deepseek")
    monkeypatch.setenv("NOVERIN_MODEL", "deepseek-flash")
    monkeypatch.setenv("NOVERIN_API_KEY", "test-key")
    monkeypatch.setenv("NOVERIN_BASE_URL", "https://api.deepseek.com")
    requests = []

    async def send(client, request, **kwargs):
        payload = json.loads(request.content)
        if not payload["stream"]:
            return httpx.Response(200, request=request, json={
                "id": "test-followup", "object": "chat.completion", "created": 0, "model": "deepseek-flash",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "[]"}, "finish_reason": "stop"}],
            })
        requests.append((payload, request.extensions["timeout"]))
        chunk = {
            "id": "test", "object": "chat.completion.chunk", "created": 0, "model": "deepseek-flash",
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Done"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11},
        }
        return httpx.Response(200, request=request, headers={"content-type": "text/event-stream"},
                              content=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode())

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    metrics, _ = await execute_episode(MagicMock(), _screen("white"), "probe", "Read the screen.",
                                       1, True, method=method, context_window_override=1_000_000)
    assert len(requests) == 1, metrics
    payload, timeout = requests[0]
    assert payload["model"] == "deepseek-flash"
    assert payload["max_tokens"] == 8192
    assert payload["reasoning_effort"] == "low"
    assert timeout["read"] == 120
    assert payload["stream"] is True
    assert payload["tools"]
    images = [part["image_url"]
              for message in payload["messages"] if isinstance(message["content"], list)
              for part in message["content"] if part["type"] == "image_url"]
    assert images == []


def test_osworld_default_action_budget():
    from argparse import ArgumentParser

    parser = ArgumentParser()
    osworld2.OSWorld2Adapter().add_arguments(parser)
    assert parser.parse_args([]).max_actions == 500
    assert parser.parse_args(["--max-actions", "5"]).max_actions == 5


@pytest.mark.parametrize("method", ["noverin", "react"])
@pytest.mark.parametrize("case", ["finish", "truncated", "uncertain"])
async def test_osworld_episode_stops_before_later_gui_calls(monkeypatch, method, case):
    from noverin.evals.osworld_tools import execute_episode
    from noverin.llm.client import ModelClient
    from noverin.llm.types import ModelReply

    monkeypatch.setenv("NOVERIN_PROVIDER", "deepseek")
    monkeypatch.setenv("NOVERIN_MODEL", "deepseek-flash")
    monkeypatch.setenv("NOVERIN_API_KEY", "test-key")
    monkeypatch.setenv("NOVERIN_BASE_URL", "https://api.deepseek.com")

    click = {"id": "later", "name": "osworld_click", "arguments": {"x": 2, "y": 3}}
    first = ({"id": "finish", "name": "osworld_finish", "arguments": {"status": "done"}}
             if case == "finish" else
             {"id": "first", "name": "osworld_click", "arguments": {"x": 4, "y": 5}})
    main_requests = []

    async def complete(self, messages, extra_tools=None, base_tools=None, **kwargs):
        tools = [*(extra_tools or []), *(base_tools or [])]
        usage = {"input_tokens": 10, "output_tokens": 1, "total_tokens": 11}
        if any(tool["function"]["name"] == "osworld_finish" for tool in tools):
            main_requests.append(messages)
            return ModelReply(None, None, [first, click], usage,
                              stop_reason="length" if case == "truncated" else "tool_calls")
        return ModelReply("[]", None, [], usage, stop_reason="stop")

    monkeypatch.setattr(ModelClient, "complete", complete)
    env = MagicMock()
    env.step.return_value = (_screen("green"), 0, True, {})
    if case == "uncertain":
        env.step.side_effect = RuntimeError("VM response lost")
    metrics, uncertain = await execute_episode(
        env, _screen("white"), "probe", "Read the screen.", 3, True,
        method=method, context_window_override=1_000_000,
    )
    assert len(main_requests) == 1, metrics
    if case == "finish":
        env.step.assert_called_once_with("DONE")
        assert metrics["status"] == "completed"
        assert metrics["tool_calls"] == 1
        assert metrics["actions"] == 0
        assert not uncertain
    elif case == "truncated":
        env.step.assert_not_called()
        assert metrics["stop_reason"] == "output_truncated"
        assert metrics["tool_calls"] == 0
        assert metrics["actions"] == 0
        assert not uncertain
    else:
        env.step.assert_called_once_with("pyautogui.click(4, 5, clicks=1, button='left')")
        assert metrics["stop_reason"] == "tool_outcome_unknown"
        assert metrics["tool_calls"] == 1
        assert metrics["actions"] == 1
        assert uncertain


def _observation_result(name, content):
    return {"role": "tool", "name": name, "tool_call_id": "observation", "content": content}


async def test_osworld_images_only_follow_explicit_observation(tmp_path):
    env = MagicMock()
    env.step.return_value = (_screen("blue"), 0, False, {})
    env.observe.return_value = _screen("red")
    tools = OSWorldTools(env, _screen("white"), tmp_path, max_actions=2)
    kwargs = dict(data_dir=tmp_path, provider="deepseek", api_style=None, estimator=TokenEstimator())
    tools._capture(_screen("white"))
    assert attach_osworld_screenshot([], 5000, **kwargs) == (None, 0)
    output = await tools.execute("run", "osworld_click", {"x": 2, "y": 3}, "click", mode="normal")
    assert json.loads(output)["screen_changed"] and tools.changed_actions == 1
    click = _observation_result("osworld_click", output)
    assert attach_osworld_screenshot([click], 5000, **kwargs) == (None, 0)
    observed = _observation_result("osworld_observe", await tools.execute(
        "run", "osworld_observe", {}, "observe", mode="normal",
    ))
    message, cost = attach_osworld_screenshot([observed], 5000, **kwargs)
    assert message["content"][1]["image_url"]["detail"] == "original"
    assert 1024 <= cost < 2 * 1024
    with pytest.raises(ContextLimitError):
        attach_osworld_screenshot([observed], cost - 1, **kwargs)
    assert attach_osworld_screenshot([observed, {"role": "assistant"}], 5000, **kwargs) == (message, cost)
    assert attach_osworld_screenshot([observed, click], 5000, **kwargs) == (message, cost)
    assert attach_osworld_screenshot([observed, {"role": "assistant"}], cost - 1, **kwargs) == (None, 0)
    assert tools.actions == 1
    assert len(list((tmp_path / "screenshots").glob("*.png"))) == 3


async def test_osworld_zoom_sends_only_requested_crop(tmp_path):
    tools = OSWorldTools(MagicMock(), _screen("white"), tmp_path, max_actions=2)
    for color in ("white", "black", "red", "green", "blue", "blue"):
        tools._capture(_screen(color))
    kwargs = dict(data_dir=tmp_path, provider="deepseek", api_style=None, estimator=TokenEstimator())
    assert attach_osworld_screenshot([], 10_000, **kwargs) == (None, 0)
    assert len(list((tmp_path / "screenshots").glob("*.png"))) == 5
    result = await tools.execute("run", "osworld_zoom", {"x": 2, "y": 3, "width": 8, "height": 9},
                                 "zoom", mode="normal")
    assert json.loads(result)["origin"] == [2, 3]
    zoomed, _ = attach_osworld_screenshot([_observation_result("osworld_zoom", result)], 10_000, **kwargs)
    assert "(2, 3)" in zoomed["content"][0]["text"]
    assert sum(part["type"] == "image_url" for part in zoomed["content"]) == 1
    assert tools.actions == 0


@pytest.mark.parametrize("method", ["noverin", "react"])
async def test_osworld_episode_visual_requests_are_on_demand(monkeypatch, method):
    from noverin.evals.osworld_tools import execute_episode
    from noverin.llm.client import ModelClient
    from noverin.llm.types import ModelReply

    monkeypatch.setenv("NOVERIN_PROVIDER", "deepseek")
    monkeypatch.setenv("NOVERIN_MODEL", "deepseek-flash")
    monkeypatch.setenv("NOVERIN_API_KEY", "test-key")
    monkeypatch.setenv("NOVERIN_BASE_URL", "https://api.deepseek.com")
    env = MagicMock()
    env.observe.return_value = _screen("red")
    env.step.side_effect = [(_screen("blue"), 0, False, {}), (_screen("green"), 0, True, {})]
    image_counts = []
    calls = [
        ("osworld_observe", {}),
        ("osworld_click", {"x": 2, "y": 3}),
        ("osworld_finish", {"status": "done"}),
    ]

    async def complete(self, messages, extra_tools=None, base_tools=None, **kwargs):
        usage = {"input_tokens": 10, "output_tokens": 1, "total_tokens": 11}
        definitions = [*(extra_tools or []), *(base_tools or [])]
        if not any(tool["function"]["name"] == "osworld_finish" for tool in definitions):
            return ModelReply("[]", None, [], usage, stop_reason="stop")
        index = len(image_counts)
        image_counts.append(sum(
            part["type"] == "image_url"
            for message in messages if isinstance(message.get("content"), list)
            for part in message["content"]
        ))
        name, arguments = calls[index]
        return ModelReply(None, None, [{"id": str(index), "name": name, "arguments": arguments}],
                          usage, stop_reason="tool_calls")

    monkeypatch.setattr(ModelClient, "complete", complete)
    metrics, uncertain = await execute_episode(
        env, _screen("white"), "probe", "Read the screen.", 3, True,
        method=method, context_window_override=1_000_000,
    )
    assert image_counts == [0, 1, 1], metrics
    assert metrics["status"] == "completed" and not uncertain
    env.observe.assert_called_once()
    assert metrics["actions"] == 1


async def test_osworld_preserves_task_and_requested_frame_after_compaction(tmp_path):
    tools = OSWorldTools(MagicMock(), _screen("white"), tmp_path, max_actions=2)
    manager = ContextManager(AsyncMock())
    instruction = {"role": "user", "content": "Keep the original and edit only the working copy."}
    history = [{"role": "assistant", "content": f"Observation {n}:" + " old" * 4000} for n in range(16)]
    observed = _observation_result("osworld_observe", json.dumps(tools._capture(_screen("red"))))
    history += [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "observation", "type": "function", "function": {"name": "osworld_observe", "arguments": "{}"}},
        ]},
        observed,
    ]
    summarize = AsyncMock(return_value="\n".join(f"## {heading}\nWork in progress." for heading in SUMMARY_SECTIONS))
    _, messages, context, frame = await prepare_request(
        manager, [{"role": "system", "content": "System"}, instruction, *history],
        provider="deepseek", model_name="deepseek-flash", tool_definitions=[],
        force_final=False, summarizer=summarize, initial_context=None,
        prepare_image=partial(attach_osworld_screenshot, data_dir=tmp_path, provider="deepseek",
                              api_style=None, estimator=manager.estimator),
    )
    assert ContextSnapshot.model_validate(context).image_attached
    assert context["summary_validated"] and context["dropped_messages"] > 0
    assert instruction in messages
    assert frame["content"][1]["type"] == "image_url"


@pytest.mark.parametrize("receipt", [None, {"status": "error", "returncode": 1}])
def test_osworld_uncertain_guest_action_is_never_replayed(receipt):
    env = MagicMock()
    controller = env.controller
    controller.retry_times = 3
    command = "pyautogui.press('tab')"

    def execute(actual):
        assert actual == command and controller.retry_times == 1
        return receipt

    controller.execute_python_command.side_effect = execute
    env.step.side_effect = lambda action: controller.execute_python_command(action)
    with pytest.raises(RuntimeError, match="Guest did not confirm"):
        verified_step(env, command)
    assert controller.retry_times == 3
    controller.execute_python_command.assert_called_once_with(command)


def test_v2_score_payload():
    payload = {"score": 0.75, "details": {"check": True}}
    assert osworld2.grade_payload(payload) == (0.75, payload)
    assert osworld2.grade_payload(1) == (1.0, {"score": 1})
    for invalid in (1.1, -0.1, float("nan")):
        with pytest.raises(ValueError):
            osworld2.grade_payload(invalid)
    with pytest.raises(KeyError):
        osworld2.grade_payload({})


def test_v2_task_selection(tmp_path):
    examples = tmp_path / "evaluation_examples"
    examples.mkdir()
    full = {"tasks": [f"{i:03d}" for i in range(1, 109)]}
    (examples / "test_v2.json").write_text(json.dumps(full))
    assert osworld2.select_tasks(tmp_path, None, ["003"], None) == ["003"]
    index = examples / "subset.json"
    index.write_text(json.dumps({"tasks": ["003", "001"]}))
    assert osworld2.select_tasks(tmp_path, index, [], 1) == ["003"]
    with pytest.raises(ValueError):
        osworld2.select_tasks(tmp_path, index, ["002"], None)


def test_committed_offline50(tmp_path):
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "evaluation/suites/offline50.json"
    manifest = json.loads(path.read_text())
    assert manifest["release"] == osworld2.RELEASE
    ids = manifest["tasks"]
    assert len(ids) == len(set(ids)) == 50
    examples = tmp_path / "evaluation_examples"
    examples.mkdir()
    (examples / "test_v2.json").write_text(json.dumps({"tasks": [f"{i:03d}" for i in range(1, 109)]}))
    assert osworld2.select_tasks(tmp_path, path, [], None) == ids


def test_v2_task_hash(tmp_path):
    task_dir = tmp_path / "evaluation_examples/task_class"
    task_dir.mkdir(parents=True)
    manifest_dir = tmp_path / "benchmark_releases"
    manifest_dir.mkdir()
    task = task_dir / "task_001.py"
    data = b"task source"
    task.write_bytes(data)
    (manifest_dir / "osworld-v2.1.task_hashes.json").write_text(json.dumps(
        {"files": {"task_001.py": {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}}}
    ))
    osworld2.verify_tasks(tmp_path, ["001"])
    task.write_bytes(b"changed")
    with pytest.raises(ValueError, match="hash mismatch"):
        osworld2.verify_tasks(tmp_path, ["001"])


def test_v2_phase_metrics():
    rows = [{"usage": {"total_tokens": 5}, "actions": 2, "status": "completed"},
            {"usage": {"total_tokens": 8}, "actions": 3, "status": "completed"}]
    totals = osworld2.aggregate_phases(rows)
    assert totals["actions"] == 5
    assert totals["usage"] == {"total_tokens": 13}
    rows[1]["usage"] = None
    assert osworld2.aggregate_phases(rows)["usage"] is None


def test_v2_vmware_requires_explicit_image(monkeypatch):
    module = MagicMock()
    monkeypatch.setitem(sys.modules, "desktop_env.desktop_env", module)
    args = Namespace(provider_name="vmware", headless=True, path_to_vm=None)
    with pytest.raises(ValueError, match="prepared V2"):
        osworld2.make_env(args, {})
    module.DesktopEnv.assert_not_called()


@pytest.mark.parametrize("uncertain", [False, True])
@pytest.mark.parametrize("method", ["noverin", "react"])
async def test_v2_grades_only_known_episode_outcomes(monkeypatch, uncertain, method):
    env = MagicMock()
    env.reset.return_value = {"screenshot": b"image"}
    env.evaluate.return_value = {"score": 0.75, "details": {"check": True}}
    execute = AsyncMock(return_value=({"status": "completed", "actions": 1}, uncertain))
    monkeypatch.setattr(osworld2, "execute_episode", execute)
    task = {"instruction": "Edit a document"}
    args = Namespace(max_actions=5, provider_name="vmware", trace=False, method=method)
    row = await osworld2.run_task(env, task, "001", args)
    assert row["method"] == method
    assert execute.call_args.args[-2:] == (method, "full")
    if uncertain:
        assert row["score"] is None and row["error"]
        env.evaluate.assert_not_called()
    else:
        assert row["score"] == 0.75 and row["resolved"] is False
        assert row["phases"][0]["official_evaluation"] == env.evaluate.return_value
        env.evaluate.assert_called_once_with()


@pytest.mark.asyncio
async def test_remote_official_grading_retry_does_not_replay_agent():
    env = MagicMock()
    env.broken = False
    env.request.return_value = {"score": 0.5, "details": {"check": True}}
    row = {
        "official_scoring_error": True,
        "official_grade_seconds": 3.0,
        "error": "RuntimeError: transient scorer transport error",
        "failure_stage": "official_grading",
        "phases": [{"phase": 1, "status": "completed", "actions": 2}],
    }

    result = await osworld2.retry_remote_official_grading(env, row)

    env.request.assert_called_once_with("evaluate", 0)
    assert result["score"] == 0.5 and result["resolved"] is False
    assert result["official_scoring_error"] is False
    assert result["official_score_recovery_attempts"] == 1
    assert result["recovered_official_score_error"] == "RuntimeError: transient scorer transport error"
    assert result["status"] == "completed"


@pytest.mark.asyncio
async def test_remote_osworld_worker_pool_separates_vm_and_api_limits(monkeypatch, tmp_path):
    from noverin.evals import osworld_remote
    from noverin.llm.transport import LiteLLMTransport

    instances = []

    class FakeRemote:
        def __init__(self, args):
            self.args = args
            self.broken = False
            self.closed = False
            self.current = None
            instances.append(self)

        def request(self, method, *values):
            if method == "verify":
                return values[1]
            if method == "preflight":
                return {"worker_platform": "win32"}
            if method == "prepare_vm":
                return values[0] if values[2] == 0 else "D:\\VM\\worker-01.qcow2"
            if method == "start":
                return None
            if method == "load":
                self.current = values[0]
                return {"instruction": self.current}
            raise AssertionError(method)

        def close(self):
            self.closed = True

    monkeypatch.setattr(osworld_remote, "RemoteOSWorld", FakeRemote)
    monkeypatch.setattr("noverin.evals.run_config.write_run_config", lambda *a, **k: None)

    active_agents = 0
    max_active_agents = 0
    active_api = 0
    max_active_api = 0

    async def fake_complete(self, *args, **kwargs):
        nonlocal active_api, max_active_api
        active_api += 1
        max_active_api = max(max_active_api, active_api)
        await asyncio.sleep(0.025)
        active_api -= 1
        return object()

    monkeypatch.setattr(LiteLLMTransport, "complete", fake_complete)

    async def fake_run_task(env, task, instance_id, args):
        nonlocal active_agents, max_active_agents
        active_agents += 1
        max_active_agents = max(max_active_agents, active_agents)
        await LiteLLMTransport(provider="deepseek", model="deepseek-flash", base_url="https://example.invalid",
                               api_key="test").complete([], [])
        await asyncio.sleep(0.01)
        active_agents -= 1
        return {"instance_id": instance_id, "score": 1.0, "resolved": True,
                "method": args.method, "status": "completed", "phases": []}

    monkeypatch.setattr(osworld2, "run_task", fake_run_task)
    args = Namespace(
        provider_name="docker", tasks=None, instance_id=["001", "002", "003", "004"],
        suite=None, task_workers=2, api_concurrency=1, max_new_tasks=None,
        path_to_vm="C:\\VM\\base.qcow2", run_id="pool-test", output=tmp_path / "results.jsonl",
        limit=None, prefetch_only=False, probe_vm=False, resume=False,
        ssh_host="eval-worker", ssh_root="C:\\example\\source",
        ssh_python="C:\\Python\\python.exe", max_actions=5, headless=True,
        method="noverin", ablation="full", trace=False,
    )
    await osworld2.run_remote(args)

    rows = [json.loads(line) for line in args.output.read_text().splitlines() if line]
    assert {row["instance_id"] for row in rows} == set(args.instance_id)
    assert {row["task_worker"] for row in rows} == {0, 1}
    assert all(row["api_concurrency"] == 1 for row in rows)
    assert max_active_agents == 2
    assert max_active_api == 1
    assert len(instances) == 2
    assert len({instance.args.path_to_vm for instance in instances}) == 2
    assert all(row["task_load_seconds"] >= 0 and row["worker_boot_seconds"] >= 0 for row in rows)
    assert all(row["worker_elapsed_seconds"] > row["task_load_seconds"] for row in rows)
    assert all(datetime.fromisoformat(row["task_finished_at_utc"])
               > datetime.fromisoformat(row["task_started_at_utc"]) for row in rows)
    first_by_worker = {}
    for row in rows:
        first_by_worker.setdefault(row["task_worker"], row)
        if row["task_started_at_utc"] < first_by_worker[row["task_worker"]]["task_started_at_utc"]:
            first_by_worker[row["task_worker"]] = row
    first_intervals = [(datetime.fromisoformat(row["task_started_at_utc"]),
                        datetime.fromisoformat(row["task_finished_at_utc"]))
                       for row in first_by_worker.values()]
    assert min(end for _, end in first_intervals) > max(start for start, _ in first_intervals)


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_fast", [False, True])
async def test_remote_osworld_resume_skips_valid_saved_task(monkeypatch, tmp_path, fail_fast):
    from noverin.evals import osworld_remote

    class FakeRemote:
        def __init__(self, args):
            self.broken = False

        def request(self, method, *values):
            if method == "verify":
                return values[1]
            if method == "preflight":
                return {"worker_platform": "win32"}
            if method == "prepare_vm":
                return values[0]
            if method in {"start", "load"}:
                return None if method == "start" else {"instruction": values[0]}
            raise AssertionError(method)

        def close(self):
            pass

    monkeypatch.setattr(osworld_remote, "RemoteOSWorld", FakeRemote)
    monkeypatch.setattr("noverin.evals.run_config.write_run_config", lambda *a, **k: None)
    calls = []

    async def fake_run_task(env, task, instance_id, args):
        calls.append(instance_id)
        if fail_fast and instance_id == "003":
            return {"instance_id": instance_id, "score": None, "resolved": None,
                    "infrastructure_error": True, "failure_stage": "environment",
                    "method": args.method, "status": "failed", "phases": []}
        # A valid zero score must not trigger fail-fast.
        return {"instance_id": instance_id, "score": 0.0, "resolved": False,
                "method": args.method, "status": "completed", "phases": []}

    monkeypatch.setattr(osworld2, "run_task", fake_run_task)
    output = tmp_path / "results.jsonl"
    output.write_text("\n".join([
        json.dumps({"instance_id": "001", "score": 1.0, "resolved": True}),
        json.dumps({"instance_id": "002", "score": None, "agent_completed": True,
                    "official_scoring_error": True}),
    ]) + "\n")
    args = Namespace(
        provider_name="docker", tasks=None,
        instance_id=["001", "002", "003", "004"] if fail_fast else ["001", "002"], suite=None,
        task_workers=1, api_concurrency=1, max_new_tasks=None, fail_fast=fail_fast,
        path_to_vm="C:\\VM\\base.qcow2", run_id="resume-test", output=output,
        limit=None, prefetch_only=False, probe_vm=False, resume=True,
        ssh_host="eval-worker", ssh_root="C:\\example\\source",
        ssh_python="C:\\Python\\python.exe", max_actions=5, headless=True,
        method="noverin", ablation="full", trace=False,
    )
    if fail_fast:
        with pytest.raises(RuntimeError, match="Worker failure"):
            await osworld2.run_remote(args)
        assert calls == ["002", "003"]
        rows = [json.loads(line) for line in output.read_text().splitlines()]
        assert rows[-1]["instance_id"] == "003" and rows[-1]["infrastructure_error"]
        assert rows[-2]["score"] == 0.0 and osworld2.has_official_grade(rows[-2])
    else:
        await osworld2.run_remote(args)
        assert calls == ["002"]


async def test_osworld_live_log_reports_context_and_gui_outcome(tmp_path, capsys):
    env = MagicMock()
    env.observe.return_value = _screen("white")
    env.step.return_value = (_screen("green"), 0, False, {})
    tools = OSWorldTools(env, _screen("white"), tmp_path, max_actions=2)
    tools.instance_id = "019"
    tools.log_context(1, {"image_tokens_estimated": 1024, "compacted": True}, 0.01)
    await tools.execute("run", "osworld_observe", {}, "observe", mode="normal")
    tools.log_context(2, {"image_tokens_estimated": 2048}, 0.01)
    await tools.execute("run", "osworld_click", {"x": 2, "y": 3}, "click", mode="normal")
    output = capsys.readouterr().out
    assert "[019 step=1] Context" in output
    assert "image_tokens_est=1024 compacted=True" in output
    assert "step_elapsed=" in output
    assert '[019 step=2] GUI osworld_click started | args={"x":2,"y":3}' in output
    assert "vm_rpc=" in output and "capture=" in output
    assert "screen_changed=True" in output and "screenshot=" in output


def test_osworld_log_arguments_excludes_typed_text():
    assert json.loads(log_arguments({"text": "secret"})) == {"text_chars": 6}
    assert json.loads(log_arguments({"question": "private"})) == {"question_chars": 7}


def test_osworld_final_log_includes_actual_stop_reason(capsys):
    osworld2.print_task_result({"instance_id": "019", "score": 0.0, "resolved": False,
                               "status": "incomplete", "stop_reason": "timeout"})
    output = capsys.readouterr().out
    assert "score=0.0" in output and "stop_reason=timeout" in output


def test_osworld_visual_diagnostics_missing_file(tmp_path):
    from noverin.harness.context.manager import TokenEstimator

    ref = "a" * 32
    reports = []
    image, cost = attach_osworld_screenshot(
        [{"role": "user", "content": "task"},
         {"role": "tool", "name": "osworld_observe",
          "content": json.dumps({"screenshot_ref": ref})}],
        10000, data_dir=tmp_path, provider="deepseek", api_style=None,
        estimator=TokenEstimator(), diagnostics=reports.append,
    )
    assert image is None and cost == 0
    assert reports[0]["excluded"] == {ref: "file_missing"}
    assert reports[0]["images"] == []


def test_osworld_final_step_logged_once(tmp_path, capsys):
    tools = OSWorldTools(MagicMock(), _screen("white"), tmp_path, max_actions=2)
    tools.log_context(1, {}, 0.01)
    tools.finish_step()
    tools.finish_step()
    assert capsys.readouterr().out.count("step_elapsed=") == 1


def test_osworld_model_response_log_redacts_content(tmp_path, capsys):
    tools = OSWorldTools(MagicMock(), _screen("white"), tmp_path, max_actions=2)
    tools.log_event("assistant_message", 1, {
        "model_stop_reason": "length",
        "message": {"content": "secret", "reasoning": "private",
                    "tool_calls": [{"id": "call1", "name": "osworld_click"}]},
        "usage": {"cached_input_tokens": 20},
    })
    output = capsys.readouterr().out
    assert "truncated=True" in output and "cached_input_tokens=20" in output
    assert "call1" in output and "secret" not in output and "private" not in output
