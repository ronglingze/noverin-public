from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
import os
import re
import secrets
import sys
import threading
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import parse_qs, urlsplit

import anyio
import uvicorn
from fastapi import (
    FastAPI,
    HTTPException,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Receive, Scope, Send

from . import __version__
from .api.methods import METHOD_CONTRACTS
from .api.notifications import NOTIFICATION_ADAPTERS
from .api.protocol import (
    PROTOCOL_VERSION,
    RpcErrorData,
    RpcFailure,
    RpcRequest,
    RpcSuccess,
)
from .application import Application, RpcFault
from .config import Settings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("noverin.server")
HEX_ID = re.compile(r"^[0-9a-f]{32}$")
AUTH_COOKIE = "noverin_session"


class HostGuard:
    def __init__(self, app: ASGIApp, allowed_hosts: tuple[str, ...]):
        self.app = app
        self.allowed = {name.strip("[]").lower() for name in allowed_hosts}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in {"http", "websocket"}:
            try:
                host = urlsplit("//" + Headers(scope=scope).get("host", "")).hostname
            except ValueError:
                host = None
            if host not in self.allowed:
                if scope["type"] == "websocket":
                    await WebSocket(scope, receive, send).close(code=1008)
                else:
                    await Response(status_code=400)(scope, receive, send)
                return

        async def secure_headers(message: dict) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                if headers.get("content-type", "").startswith("text/html"):
                    headers.setdefault("content-security-policy", "frame-ancestors 'none'")
                headers.setdefault("x-content-type-options", "nosniff")
            await send(message)

        await self.app(scope, receive, secure_headers if scope["type"] == "http" else send)


class Hub:
    """维护前端 WebSocket 连接，并广播 Run 状态与事件。"""

    def __init__(self) -> None:
        self.clients: dict[WebSocket, tuple[asyncio.Queue[dict], asyncio.Task]] = {}

    def send(self, ws: WebSocket, payload: dict) -> None:
        client = self.clients.get(ws)
        if client is None:
            return
        queue, writer = client
        try:
            queue.put_nowait(payload)
        except asyncio.QueueFull:
            writer.cancel()

    async def broadcast(self, method: str, params: dict[str, Any]) -> None:
        adapter = NOTIFICATION_ADAPTERS[method]
        serialized = adapter.dump_python(adapter.validate_python(params), mode="json", exclude_unset=True)
        payload = {"jsonrpc": "2.0", "method": method, "params": serialized}
        for client in self.clients:
            self.send(client, payload)


def create_app(application: Application | None = None) -> FastAPI:
    """装配本地 HTTP、WebSocket 入口及 Application 生命周期。"""
    application = application or Application()
    hub = Hub()
    application.broadcast = hub.broadcast

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await application.start()
        logger.info("Noverin Host started")
        try:
            yield
        finally:
            await application.close()

    app = FastAPI(title="Noverin Host", version=__version__, lifespan=lifespan)
    app.state.application, app.state.hub = application, hub
    settings = application.settings
    app.add_middleware(HostGuard, allowed_hosts=settings.allowed_hosts)
    token = settings.host_token.encode()
    cookie = secrets.token_urlsafe(32).encode()

    def valid_token(value: str) -> bool:
        return bool(token) and hmac.compare_digest(value.encode(), token)

    def authenticated(connection: Request | WebSocket, *, allow_cookie: bool = True) -> bool:
        return valid_token(connection.headers.get("x-noverin-token", "")) or (
            bool(token) and allow_cookie and hmac.compare_digest(connection.cookies.get(AUTH_COOKIE, "").encode(), cookie)
        )

    @app.get("/auth", response_class=HTMLResponse)
    async def login_form() -> HTMLResponse:
        return HTMLResponse(
            '<!doctype html><html lang="zh"><meta charset="utf-8"><title>Noverin Host</title>'
            '<form method="post" action="/auth"><label>访问密钥 '
            '<input type="password" name="token" required maxlength="1024"></label> '
            '<button type="submit">连接</button></form></html>',
            headers={"Cache-Control": "no-store", "Content-Security-Policy": "default-src 'none'; form-action 'self'; frame-ancestors 'none'"},
        )

    @app.post("/auth")
    async def login(request: Request) -> Response:
        origin = request.headers.get("origin", "")
        if origin not in settings.allowed_origins:
            raise HTTPException(403, "forbidden")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 4096:
                raise HTTPException(413, "request too large")
            body.extend(chunk)
        try:
            supplied, = parse_qs(body.decode("utf-8"), max_num_fields=1)["token"]
        except (ValueError, KeyError):
            raise HTTPException(401, "Invalid access credentials") from None
        if not valid_token(supplied):
            raise HTTPException(401, "Invalid access credentials")
        response = RedirectResponse("/", status_code=303, headers={"Cache-Control": "no-store"})
        response.set_cookie(AUTH_COOKIE, cookie.decode(), httponly=True, samesite="strict", secure=origin.startswith("https://"))
        return response

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "provider": application.settings.provider,
            "model": application.settings.model,
            "version": __version__,
            "protocol_version": PROTOCOL_VERSION,
            "instance_id": os.getenv("NOVERIN_HOST_INSTANCE"),
        }

    def require_auth(request: Request) -> None:
        if not authenticated(request):
            raise HTTPException(401, "Access credentials required")

    @app.get("/artifacts/{artifact_id}/content")
    async def artifact_content(artifact_id: str, request: Request) -> Response:
        require_auth(request)
        if not HEX_ID.fullmatch(artifact_id):
            raise HTTPException(404, "not found")
        path = await application.artifacts.artifact_path(artifact_id)
        if not path:
            raise HTTPException(404, "not found")
        result = await application.artifacts.artifact_get({"id": artifact_id})
        artifact = result["artifact"]
        return FileResponse(
            path,
            media_type=artifact.get("mime_type") or "application/octet-stream",
            filename=artifact.get("filename") or "artifact",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/computer/screenshots/{observation_id}.png")
    async def computer_screenshot(observation_id: str, request: Request) -> Response:
        require_auth(request)
        if not HEX_ID.fullmatch(observation_id):
            raise HTTPException(404, "not found")
        root = (application.settings.data_dir / "screenshots").resolve()
        path = (root / f"{observation_id}.png").resolve()
        try:
            path.relative_to(root)
        except ValueError:
            raise HTTPException(404, "not found") from None
        if not path.is_file():
            raise HTTPException(404, "not found")
        return FileResponse(path, media_type="image/png", headers={"Cache-Control": "no-store"})

    async def handle(ws: WebSocket, payload: Any) -> None:
        request_id: str | int | None = payload.get("id") if isinstance(payload, dict) else None
        if not isinstance(request_id, (str, int)) or isinstance(request_id, bool):
            request_id = None
        try:
            request = RpcRequest.model_validate(payload)
        except ValidationError:
            await send_error(ws, request_id, -32600, "Invalid Request")
            return
        method, params = request.method, request.params
        fn = application.methods().get(method)
        if fn is None:
            if request_id is not None:
                await send_error(ws, request_id, -32601, f"Method not found: {method}")
            return
        try:
            request_model, response_model = METHOD_CONTRACTS[method]
            try:
                params = request_model.model_validate(params).model_dump(mode="json", exclude_unset=True)
            except ValidationError as exc:
                raise RpcFault(-32602, "Invalid parameters", exc.errors(
                    include_input=False, include_context=False, include_url=False,
                )) from exc
            result = await fn(params)
            if request_id is not None:
                try:
                    result = response_model.model_validate(result).model_dump(mode="json", exclude_unset=True)
                except ValidationError as exc:
                    logger.error("RPC result did not match %s: %s", method, exc.errors(
                        include_input=False, include_context=False, include_url=False,
                    ))
                    raise RpcFault(-32603, "Internal error") from exc
                hub.send(ws, RpcSuccess(id=request_id, result=result).model_dump())
        except RpcFault as exc:
            if request_id is not None:
                await send_error(ws, request_id, exc.code, exc.message, exc.data)
        except asyncio.CancelledError:
            if request_id is not None:
                await send_error(ws, request_id, -32001, "Request cancelled")
            raise
        except Exception:
            logger.exception("RPC method %s failed", method)
            if request_id is not None:
                await send_error(ws, request_id, -32603, "Internal error")

    async def send_error(ws: WebSocket, request_id: str | int | None, code: int, message: str, data: Any = None) -> None:
        error = RpcErrorData(code=code, message=message) if data is None else RpcErrorData(code=code, message=message, data=data)
        hub.send(ws, RpcFailure(jsonrpc="2.0", id=request_id, error=error).model_dump(exclude_unset=True))

    @app.websocket("/rpc")
    async def rpc(ws: WebSocket) -> None:
        origin = ws.headers.get("origin")
        if (origin is not None and origin not in settings.allowed_origins) or not authenticated(
            ws, allow_cookie=origin in settings.allowed_origins,
        ):
            await ws.close(code=1008)
            return
        await ws.accept()
        queue: asyncio.Queue[dict] = asyncio.Queue(maxsize=128)
        tasks: set[asyncio.Task[Any]] = set()

        async def write() -> None:
            while True:
                payload = await queue.get()
                await asyncio.wait_for(ws.send_json(payload), timeout=5)

        async def read() -> None:
            while True:
                text = await ws.receive_text()
                if len(tasks) >= 32:
                    return
                try:
                    payload = json.loads(text)
                except json.JSONDecodeError:
                    await send_error(ws, None, -32700, "Parse error")
                    continue
                task = asyncio.create_task(handle(ws, payload))
                tasks.add(task)
                def finished(completed: asyncio.Task[Any]) -> None:
                    tasks.discard(completed)
                    if not completed.cancelled() and (error := completed.exception()):
                        logger.debug("RPC response could not be delivered", exc_info=error)

                task.add_done_callback(finished)
        writer = asyncio.create_task(write())
        reader = asyncio.create_task(read())
        hub.clients[ws] = (queue, writer)
        try:
            await asyncio.wait((reader, writer), return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            pass
        finally:
            hub.clients.pop(ws, None)
            connected = not reader.done() or (not reader.cancelled() and not isinstance(reader.exception(), WebSocketDisconnect))
            pending = (reader, writer, *tasks)
            for task in pending:
                task.cancel()
            with anyio.CancelScope(shield=True):
                await asyncio.gather(*pending, return_exceptions=True)
                if connected:
                    try:
                        await asyncio.wait_for(ws.close(code=1013), timeout=1)
                    except (WebSocketDisconnect, OSError, RuntimeError, TimeoutError):
                        pass

    if application.settings.web_dir:
        @app.get("/")
        async def web_home(request: Request) -> Response:
            if not authenticated(request):
                return RedirectResponse("/auth", headers={"Cache-Control": "no-store"})
            return FileResponse(settings.web_dir / "index.html", headers={"Cache-Control": "no-store"})

        app.mount("/", StaticFiles(directory=application.settings.web_dir, html=True), name="web")
    return app


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Noverin local host")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args(argv)
    settings = Settings()
    if len(settings.host_token.encode()) < 32:
        parser.error("NOVERIN_HOST_TOKEN must be at least 32 bytes")
    server = uvicorn.Server(uvicorn.Config(
        create_app(Application(settings)), host=args.host or settings.host,
        port=args.port if args.port is not None else settings.port, log_level="info", timeout_graceful_shutdown=5,
        ws_max_size=1024 * 1024, ws_max_queue=16,
    ))
    if os.getenv("NOVERIN_PARENT_PIPE") == "1":
        def watch_parent() -> None:
            sys.stdin.buffer.read(1)
            server.should_exit = True

        threading.Thread(target=watch_parent, daemon=True).start()
    server.run()



if __name__ == "__main__":
    main()
