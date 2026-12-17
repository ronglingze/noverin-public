import asyncio
from dataclasses import replace
from itertools import count

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
import pytest

from noverin.llm.types import ModelReply
from noverin.api.methods import METHOD_CONTRACTS
from noverin.application import Application
from noverin.config import Settings
from noverin.llm.client import ModelClient
from noverin.application.secrets import SecretStore
from noverin.server import Hub, create_app


def test_host_authenticates_rpc_and_private_http_independently_of_origin(tmp_path, monkeypatch):
    monkeypatch.setattr(SecretStore, "permission_signing_key", lambda self: None)
    origin = "https://testserver"
    token = "fixture-remote-token-32-bytes-minimum"
    application = Application(replace(
        Settings(), workspace_dir=tmp_path / "workspace", data_dir=tmp_path / "data",
        user_skills_dir=tmp_path / "skills", computer_enabled=False, host_token=token,
        allowed_hosts=("testserver",), allowed_origins=(origin,),
    ))
    path = f"/computer/screenshots/{'a' * 32}.png"
    (application.settings.data_dir / path.removeprefix("/computer/")).write_bytes(b"fixture")
    with TestClient(create_app(application), base_url=origin) as client:
        for headers in ({}, {"origin": origin}, {"x-noverin-token": token, "origin": "https://other.invalid"}):
            with pytest.raises(WebSocketDisconnect) as refused, client.websocket_connect("/rpc", headers=headers):
                pytest.fail("Unauthenticated websocket accepted")
            assert refused.value.code == 1008
        assert client.get(path).status_code == 401
        assert client.get(f"/artifacts/{'b' * 32}/content").status_code == 401
        assert client.get(path, headers={"host": "untrusted.invalid", "x-noverin-token": token}).status_code == 400
        assert client.get(path, headers={"x-noverin-token": token}).content == b"fixture"
        assert client.post("/auth", data={"token": token}).status_code == 403
        login = client.post("/auth", data={"token": token}, headers={"origin": origin}, follow_redirects=False)
        assert login.status_code == 303
        assert all(flag in login.headers["set-cookie"] for flag in ("HttpOnly", "SameSite=strict", "Secure"))
        assert client.get(path).content == b"fixture"
        with client.websocket_connect("wss://testserver/rpc", headers={"origin": origin}) as socket:
            socket.send_json({"jsonrpc": "2.0", "id": 1, "method": "project.list", "params": {}})
            assert "result" in socket.receive_json()


async def test_slow_websocket_cannot_delay_broadcast_to_another_client():
    hub = Hub()
    slow, healthy = object(), object()
    stalled, receiving = asyncio.Queue(maxsize=1), asyncio.Queue(maxsize=1)
    stalled.put_nowait({"pending": True})
    writers = [asyncio.create_task(asyncio.Event().wait()) for _ in range(2)]
    hub.clients.update({slow: (stalled, writers[0]), healthy: (receiving, writers[1])})
    try:
        await hub.broadcast("run.status", {
            "run_id": "run", "status": "running", "conversation_id": "conversation", "project_id": "project",
        })
        assert receiving.get_nowait()["method"] == "run.status"
        await asyncio.sleep(0)
        assert writers[0].cancelled() and not writers[1].done()
    finally:
        for writer in writers:
            writer.cancel()
        await asyncio.gather(*writers, return_exceptions=True)


def test_websocket_contract_includes_every_rpc_and_keeps_wiki_version_separate(tmp_path, monkeypatch):
    monkeypatch.setattr(SecretStore, "permission_signing_key", lambda self: None)
    monkeypatch.setattr(SecretStore, "get", lambda *args, **kwargs: "")
    application = Application(replace(
        Settings(), workspace_dir=tmp_path / "workspace", data_dir=tmp_path / "data",
        user_skills_dir=tmp_path / "skills", computer_enabled=False,
        host_token="fixture-host-token-of-at-least-32-bytes", allowed_hosts=("testserver",),
    ))
    assert set(application.methods()) == set(METHOD_CONTRACTS)
    checks = dict.fromkeys(("relevance", "source", "applicability", "sensitive_information", "prompt_injection"), True)
    with TestClient(create_app(application)) as client, client.websocket_connect(
        "/rpc", headers={"x-noverin-token": application.settings.host_token},
    ) as socket:
        ids = count(1)

        def rpc(method, **params):
            request_id = next(ids)
            socket.send_json({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
            while (reply := socket.receive_json()).get("id") != request_id:
                continue
            return reply

        invalid = rpc("conversation.send", conversation_id="not-used", content=" ", mode="invalid")
        assert invalid["error"]["code"] == -32602
        assert all("input" not in error for error in invalid["error"]["data"])
        assert "result" in rpc("extension.list")
        assert "result" in rpc("memory.list")
        assert "result" in rpc("computer.status")
        assert "result" in rpc("model_settings.get")

        def result(method, **params):
            reply = rpc(method, **params)
            assert "result" in reply, reply
            return reply["result"]

        project_id = result("project.list")["default_project_id"]
        draft = dict(title="Wiki fixture", summary="summary", content="version one", source_type="manual", source_ref="test", applicability="test")
        first = result("wiki.propose", project_id=project_id, **draft)["entry"]
        result("wiki.approve", project_id=project_id, entry_id=first["id"], checks=checks)
        revised = result("wiki.propose", project_id=project_id, supersedes_id=first["id"], **(draft | {"content": "version two"}))["entry"]
        result("wiki.approve", project_id=project_id, entry_id=revised["id"], checks=checks)

        async def complete(self, messages, *args, **kwargs):
            last = messages[-1]
            if last["role"] == "user":
                calls = [{"id": "catalog", "name": "tool_search", "arguments": {"query": "wiki_read"}}]
                return ModelReply(None, None, calls, {})
            if last["name"] == "tool_search":
                calls = [{"id": "wiki", "name": "wiki_read", "arguments": {"entry_id": revised["id"]}}]
                return ModelReply(None, None, calls, {})
            assert "version two" in last["content"]
            return ModelReply("verified", None, [], {})

        monkeypatch.setattr(ModelClient, "complete", complete)
        conversation_id = result("conversation.create", project_id=project_id)["conversation"]["id"]
        run = result("conversation.send", conversation_id=conversation_id, content="Read the revised entry")
        assert run["content"] == "verified"
        trace = result("trace.get", run_id=run["run"]["id"])
        event = next(event for event in trace["events"] if event["type"] == "wiki_read")
        assert event["version"] == 1
        assert event["entry_version"] == 2
        assert len(result("wiki.history", project_id=project_id, entry_id=revised["id"])["versions"]) == 2
