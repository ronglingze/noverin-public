"""Opt-in TextEdit GUI check and verifier for interactive Noverin Runs."""

import argparse
import asyncio
import json
import os
import sqlite3
import sys
from contextlib import AsyncExitStack
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4


def nodes(node):
    yield node
    for child in node.get("children", []):
        yield from nodes(child)


def control(tree, predicate):
    matches = [node["ref_id"] for node in nodes(tree) if node.get("ref_id") and predicate(node)]
    if len(matches) != 1:
        raise AssertionError(f"Expected one TextEdit control, found {len(matches)}")
    return matches[0]


async def drive_textedit(note: Path, data_dir: Path) -> None:
    """Drive real MCP/CLI tools with a fixed sequence and real approval decisions."""
    from noverin.application import Application
    from noverin.config import Settings
    from noverin.harness.state.recovery import workspace_snapshot
    from noverin.harness.tools.desktop import DESKTOP_PREFIX
    from noverin.util import now

    os.environ["AGENT_DESKTOP_HOME"] = str(data_dir / "agent-desktop")
    settings = replace(
        Settings(), computer_enabled=True, data_dir=data_dir,
        workspace_dir=data_dir / "workspace", user_skills_dir=data_dir / "skills",
    )
    host = Application(settings)
    approvals = []

    async def decide(method, item):
        if method != "approval.required":
            return
        scopes = item["available_scopes"]
        target = item["desktop_target"]
        if not target["reusable"]:
            assert scopes == ["once"], f"Unexpected scopes for {item['tool_name']}: {scopes}"
        scope = "run_app" if "run_app" in scopes else "once"
        approvals.append((item["tool_name"], scope, item["arguments"].get("combo")))
        await host.approvals.approval_approve({"approval_id": item["id"], "scope": scope})

    host.broadcast = decide
    await host.start()
    try:
        status = await host.computer.status()
        if not status["available"]:
            raise RuntimeError(status["reason"])
        cid = (await host.workspace.conversation_create({}))["conversation"]["id"]
        run = await host._new_run(cid, f"Real TextEdit E2E: {note.name}", "normal")
        await host._transition_run(run, "running")
        step = 0
        async with AsyncExitStack() as resources:
            workspace = settings.workspace_dir.resolve()
            tools = await host._prepare_run_tools(run, workspace, workspace_snapshot(workspace), None, resources)
            tools.freeze("normal")
            search = await tools.dispatch(run["id"], 1, {
                "id": "gui-search", "name": "tool_search", "arguments": {"query": "computer desktop"},
            }, "normal")
            if not search.success:
                raise AssertionError(f"Desktop tool discovery failed: {search.error}\n{search.output}")
            activated = json.loads(search.output).get("activated", [])
            if not all(name in activated for name in (
                DESKTOP_PREFIX + "desktop_launch", DESKTOP_PREFIX + "desktop_press",
                DESKTOP_PREFIX + "desktop_type", DESKTOP_PREFIX + "desktop_get",
            )):
                raise AssertionError(f"Desktop tool search did not activate the required tools: {activated}")
            tools.freeze("normal")

            step = 1

            async def call(command, *, observe_effect=False, **arguments):
                nonlocal step
                step += 1
                name = DESKTOP_PREFIX + "desktop_" + command
                args = {"id": f"gui-{step}", "name": name, "arguments": arguments}
                result = await tools.dispatch(run["id"], step, args, "normal")
                if not result.success and not (observe_effect and result.uncertain):
                    raise AssertionError(f"{command}: {result.error}\n{result.output}")
                print(f"{step}. {command} {'awaits verification' if result.uncertain else 'verified'}", flush=True)
                return json.loads(result.output) if result.output else {}

            async def snapshot(**arguments):
                result = await call("snapshot", **arguments)
                return result["structuredContent"]["data"]

            launch = await call("launch", app="com.apple.TextEdit", activate=True)
            initial = launch["structuredContent"]["data"]["window"]["id"]
            await call("list_windows")
            created = await call("press", window_id=initial, combo="cmd+n", observe_effect=True)
            observation = created.get("observation", {})
            assert observation.get("change") == "new_window", "TextEdit did not expose a new window to inspect"
            window_id = observation["window_id"]
            assert window_id != initial
            document = await snapshot(window_id=window_id)
            if any(node.get("role") in {"ruler", "toolbar"} for node in nodes(document["tree"])):
                await call("press", window_id=window_id, combo="cmd+shift+t", observe_effect=True)
                document = await snapshot(window_id=window_id)
                assert not any(node.get("role") in {"ruler", "toolbar"} for node in nodes(document["tree"]))
            body = control(document["tree"], lambda node: node.get("native_id", {}).get("value") == "First Text View")
            await call("type", ref_id=body, text="test")
            document = await snapshot(window_id=window_id)
            body = control(document["tree"], lambda node: node.get("native_id", {}).get("value") == "First Text View")
            observed = await call("get", ref_id=body, property="value")
            assert observed["structuredContent"]["data"]["value"] == "test"
            assert sum(scope == "run_app" for _, scope, _ in approvals) == 1
            assert not any(name.endswith(("desktop_type", "desktop_get")) for name, _, _ in approvals)

            await host.computer._cli("focus-window", f"--window-id={initial}")
            await call("press", window_id=window_id, combo="cmd+s", observe_effect=True)
            assert any(combo == "cmd+s" and scope == "once" for _, scope, combo in approvals)
            await snapshot(window_id=window_id)
            sheet = await snapshot(window_id=window_id, surface="sheet")
            assert sheet.get("tree", {}).get("role") == "sheet", "TextEdit did not open a save sheet"
            def desktop_folder(node):
                return node.get("role") == "treeitem" and node.get("name") in {"Desktop", "桌面"}

            if any(desktop_folder(node) for node in nodes(sheet["tree"])):
                folder = control(sheet["tree"], desktop_folder)
                if not any(desktop_folder(node) and "selected" in node.get("states", [])
                           for node in nodes(sheet["tree"])):
                    await call("click", ref_id=folder, observe_effect=True)
            else:
                await call("press", window_id=window_id, combo="cmd+shift+d", observe_effect=True)
                await snapshot(window_id=window_id)
            sheet = await snapshot(window_id=window_id, surface="sheet")
            filename = control(sheet["tree"], lambda node: node.get("role") == "textfield"
                               and node.get("name") in {"Save As:", "存储为：", "保存为："})
            await call("set_value", ref_id=filename, value=note.name)
            sheet = await snapshot(window_id=window_id, surface="sheet")
            save = control(sheet["tree"], lambda node: node.get("role") == "button"
                           and node.get("name") in {"Save", "存储", "保存"})
            await call("click", ref_id=save, observe_effect=True)
            async with asyncio.timeout(5):
                while not note.is_file():
                    await asyncio.sleep(0.1)
            assert note.read_bytes() == b"test", f"Unexpected TextEdit file contents at {note}"
            await host._transition_run(run, "completed", completed_at=now(), stop_reason="completed")
        await host.computer.end_run(run["id"])
        assert host.computer.owner is None and not host.computer.app_grants(run["id"])
        print(f"Verified real TextEdit output at {note}.")
    finally:
        await host.close()


def main() -> None:
    if sys.platform != "darwin":
        raise SystemExit("This check needs an unlocked macOS graphical session.")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=Path(__file__).resolve().parents[1] / "backend/.noverin/noverin.db")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--verify", metavar="FILENAME", help="Check an existing run made with a unique test filename")
    mode.add_argument("--drive", action="store_true", help="Run the real GUI sequence through the Noverin Harness without a model")
    args = parser.parse_args()
    filename = args.verify or f"Noverin-Desktop-E2E-{uuid4().hex[:8]}.txt"
    if Path(filename).name != filename or not filename.startswith("Noverin-") or not filename.endswith(".txt"):
        raise SystemExit("Use a unique Noverin-… .txt filename.")
    note = Path.home() / "Desktop" / filename
    if args.drive:
        if note.exists():
            raise SystemExit("The test file already exists. Start again for a new filename.")
        with TemporaryDirectory(prefix="noverin-textedit-") as directory:
            asyncio.run(drive_textedit(note, Path(directory)))
        return
    if not args.verify:
        if note.exists():
            raise SystemExit("The test file already exists. Start again for a new filename.")
        print(f"""Open TextEdit and keep one ordinary window available. Send this in a new Noverin conversation:

只使用 Computer Use。在 TextEdit 新建纯文本文稿，输入 test，将它保存到桌面，文件名为 {filename}。
使用 window_id 绑定前台快捷键。新建后重新确认新窗口，按需前台执行快捷键，使用辅助功能检查输入和保存结果。
若文件已存在请停止。不要使用 Shell 或其他应用。

Choose the Run app grant when offered. Approve unfamiliar shortcuts and the final Save action separately.
Optionally test takeover by pausing at the Save panel, inspecting it, and resuming the same Run.""")
        input("Press Enter after the Noverin Run has finished: ")
    with sqlite3.connect(args.database.resolve().as_uri() + "?mode=ro", uri=True) as db:
        run = db.execute(
            "SELECT id, status, stop_reason FROM runs WHERE instr(user_message, ?) > 0 ORDER BY created_at DESC LIMIT 1",
            (filename,),
        ).fetchone()
        if not run or run[1] != "completed":
            raise SystemExit(f"Noverin did not complete the test Run: {run}")
        rows = db.execute("SELECT data_json FROM events WHERE run_id=? ORDER BY sequence", (run[0],))
        events = [json.loads(payload) for (payload,) in rows]
    desktop_calls = [
        call for event in events if (call := event.get("tool_call"))
        and call["name"].startswith("mcp__agent_desktop__desktop_")
    ]
    if not any(call["name"].endswith(("desktop_type", "desktop_set_value"))
               and "test" in (call.get("arguments") or {}).values() for call in desktop_calls):
        raise SystemExit("The Run did not issue a desktop input call for the expected text.")
    if not note.is_file() or note.read_bytes() != b"test":
        raise SystemExit(f"The expected UTF-8 note was not saved correctly: {note}")
    print(f"Verified {note} from Noverin Run {run[0]}.")


if __name__ == "__main__":
    main()
