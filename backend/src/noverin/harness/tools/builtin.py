"""Implementations of built-in tools; registry and execution policy live elsewhere."""
from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import socket
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit
from zoneinfo import ZoneInfo

import httpx

from ...config import Settings
from ..security.sandbox import SandboxSupervisor, SandboxTimeout
from .dispatcher import FileWriteResult, ToolOutcomeUnknown
from .file_search import search_files
from .workspace_files import FileWriteUncertain, WorkspaceFiles


class ShellCommandError(RuntimeError):
    def __init__(self, returncode: int, output: str) -> None:
        super().__init__(f"Command exited with status {returncode}")
        self.payload = output


def _search_result_url(raw: str) -> str | None:
    """Return an HTTP result URL, unwrapping DuckDuckGo's redirect links."""
    candidate = raw.strip()
    if candidate.startswith("//"):
        candidate = "https:" + candidate
    parsed = urlsplit(candidate)
    if parsed.hostname in {"duckduckgo.com", "www.duckduckgo.com"} and parsed.path.startswith("/l/"):
        candidate = parse_qs(parsed.query).get("uddg", [""])[0]
        parsed = urlsplit(candidate)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        return None
    return candidate


class BuiltinOperations:
    """Stateless built-in handlers shared by ToolExecutor; no tool policy here."""

    def __init__(
        self, settings: Settings, sandbox: SandboxSupervisor, publish: Callable[..., Awaitable[Any]],
        publish_url: Callable[..., Awaitable[Any]] | None,
    ):
        self.settings, self.sandbox = settings, sandbox
        self.files = WorkspaceFiles(sandbox.workspace, resolver=sandbox.resolve)
        self.publish, self.publish_url = publish, publish_url

    async def _read(self, arguments: dict[str, Any], **_: Any) -> str:
        return await self.files.read(arguments)

    async def _ls(self, arguments: dict[str, Any], **_: Any) -> str:
        return await self.files.ls(arguments)

    async def _grep(self, arguments: dict[str, Any], **_: Any) -> str:
        return await asyncio.to_thread(
            search_files, self.sandbox, arguments["pattern"], directory=arguments.get("path", "."),
            limit=arguments.get("limit", 50), contents=True, glob=arguments.get("glob"),
            case_sensitive=arguments.get("case_sensitive", True),
        )

    async def _find(self, arguments: dict[str, Any], **_: Any) -> str:
        return await asyncio.to_thread(
            search_files, self.sandbox, arguments["pattern"], directory=arguments.get("path", "."),
            limit=arguments.get("limit", 50), contents=False,
        )

    async def _write(self, arguments: dict[str, Any], **context: Any) -> FileWriteResult:
        try:
            return await self.files.write(arguments, **context)
        except FileWriteUncertain as exc:
            raise ToolOutcomeUnknown(str(exc)) from exc

    async def _edit(self, arguments: dict[str, Any], **context: Any) -> FileWriteResult:
        try:
            return await self.files.edit(arguments, **context)
        except FileWriteUncertain as exc:
            raise ToolOutcomeUnknown(str(exc)) from exc

    async def _exec_command(self, arguments: dict[str, Any], **_: Any) -> str:
        command = str(arguments.get("command", ""))
        if not command.strip():
            raise ValueError("exec_command requires a non-empty shell command")
        # Match Codex / Pi / mini-SWE-agent: this is a full shell command, not
        # a shlex-split argv. Keep the existing approval and sandbox boundary.
        argv = (["cmd.exe", "/d", "/s", "/c", command] if os.name == "nt"
                else ["/bin/sh", "-c", command])
        try:
            result = await self.sandbox.run(
                argv[0], argv[1:],
                timeout=float(arguments.get("timeout_seconds", 120)),
                filesystem="host" if self.settings.benchmark_container else "workspace",
                network="allowed",
            )
        except SandboxTimeout as exc:
            raise ToolOutcomeUnknown(f"{exc}. Inspect the workspace before retrying.") from exc
        output = result.stdout + (f"\n[stderr]\n{result.stderr}" if result.stderr else "")
        output = f"exit_code={result.returncode}\n{output[-40_000:]}"
        if result.returncode:
            raise ShellCommandError(result.returncode, output)
        return output

    async def _time_now(self, arguments: dict[str, Any], **_: Any) -> str:
        timezone = str(arguments.get("timezone") or "UTC")
        try:
            current = datetime.now(ZoneInfo(timezone))
        except Exception as exc:
            raise ValueError(f"Unknown timezone: {timezone}") from exc
        return json.dumps({"timezone": timezone, "iso": current.isoformat(), "utc": datetime.now(UTC).isoformat()})

    async def _run_web_search(self, arguments: dict[str, Any], **_: Any) -> str:
        return await self._web_search(str(arguments.get("query", "")), int(arguments.get("limit", 5)))

    async def _run_http_request(self, arguments: dict[str, Any], **_: Any) -> str:
        return await self._http_request(str(arguments.get("method") or "GET").upper(), arguments)

    async def _publish_artifact(self, arguments: dict[str, Any], *, run_id: str, **_: Any) -> str:
        path, url = arguments.get("path"), arguments.get("url")
        if ("path" in arguments) == ("url" in arguments) or not (path or url):
            raise ValueError("Provide exactly one of path or url")
        if path:
            artifact = await self._publish_workspace_file(arguments, run_id)
        else:
            if self.publish_url is None:
                raise ValueError("URL publication service is unavailable")
            await self._validate_public_url(str(url))
            artifact = await self.publish_url(
                url=str(url), title=str(arguments.get("title") or url),
                description=arguments.get("description"), run_id=run_id,
            )
        return json.dumps({"artifact": artifact}, ensure_ascii=False)

    async def _publish_workspace_file(self, arguments: dict[str, Any], run_id: str) -> dict[str, Any]:
        path = self.sandbox.resolve(str(arguments.get("path") or ""))
        return await self.publish(
            path=path, title=str(arguments.get("title") or path.name),
            description=arguments.get("description"), run_id=run_id,
        )

    async def _web_search(self, query: str, limit: int) -> str:
        if not query.strip():
            raise ValueError("query is required")
        limit = max(1, min(limit, 10))
        provider = self.settings.search_provider.lower()
        if provider not in {"auto", "tavily", "duckduckgo"}:
            raise ValueError("NOVERIN_SEARCH_PROVIDER must be auto, tavily, or duckduckgo")
        if provider == "tavily" and not self.settings.tavily_api_key:
            raise ValueError("Tavily API key is required")

        if provider in {"auto", "tavily"} and self.settings.tavily_api_key:
            # The vendor SDK handles request construction and transport.
            from tavily import AsyncTavilyClient
            from tavily.errors import UsageLimitExceededError, TimeoutError as TavilyTimeoutError

            try:
                async with AsyncTavilyClient(api_key=self.settings.tavily_api_key) as client:
                    payload = await asyncio.wait_for(
                        client.search(query=query, max_results=limit, timeout=25), timeout=30,
                    )
            except (TimeoutError, TavilyTimeoutError, UsageLimitExceededError, httpx.TransportError):
                if provider == "tavily":
                    raise RuntimeError("Tavily search failed or timed out") from None
            except Exception:
                # Do not leak credential-bearing SDK errors into the model context.
                raise RuntimeError("Tavily search failed; check provider configuration") from None
            else:
                results = [
                    {"title": str(item["title"]), "url": url,
                     "snippet": str(item.get("content") or "")[:4_000], "score": item.get("score")}
                    for item in payload.get("results", [])[:limit]
                    if isinstance(item, dict) and item.get("title")
                    and (url := _search_result_url(str(item.get("url") or "")))
                ]
                return json.dumps({"query": query, "provider": "tavily", "results": results}, ensure_ascii=False)

        # Use the maintained DDGS library rather than parsing search-engine HTML.
        from ddgs import DDGS

        try:
            rows = await asyncio.wait_for(
                asyncio.to_thread(DDGS(timeout=15).text, query, max_results=limit, backend="duckduckgo"),
                timeout=30,
            )
        except Exception:
            raise RuntimeError("DuckDuckGo search failed or timed out") from None
        results = [
            {"title": str(item["title"]), "url": url, "snippet": str(item.get("body") or "")[:4_000]}
            for item in rows[:limit]
            if isinstance(item, dict) and item.get("title")
            and (url := _search_result_url(str(item.get("href") or "")))
        ]
        return json.dumps({"query": query, "provider": "duckduckgo", "results": results}, ensure_ascii=False)

    async def _http_request(self, method: str, arguments: dict[str, Any]) -> str:
        url = httpx.URL(arguments["url"])
        headers = httpx.Headers({str(key): str(value) for key, value in (arguments.get("headers") or {}).items()})
        for key in ("host", "proxy-authorization", "content-length", "transfer-encoding", "connection", "upgrade"):
            headers.pop(key, None)
        body = arguments.get("body")
        async with asyncio.timeout(30), httpx.AsyncClient(
            timeout=30, trust_env=False, limits=httpx.Limits(max_keepalive_connections=0),
        ) as client:
            for _ in range(10):
                address = await self._validate_public_url(str(url))
                direct = url.copy_with(host=address)
                request = httpx.Request(
                    method, direct, content=body,
                    headers={**headers, "host": url.netloc.decode("ascii"), "accept-encoding": "identity"},
                    extensions={"sni_hostname": url.raw_host.decode("ascii").rstrip(".")},
                )
                # Build requests directly so a redirect never inherits the client's cookie jar.
                response = await client.send(request, stream=True)
                try:
                    location = response.headers.get("location")
                    if response.status_code not in {301, 302, 303, 307, 308} or not location:
                        if response.headers.get("content-encoding", "identity").lower() != "identity":
                            raise ValueError("HTTP response used unsupported content encoding")
                        limit = 1024 * 1024
                        content = bytearray()
                        truncated = False
                        async for chunk in response.aiter_raw():
                            remaining = limit - len(content)
                            content.extend(chunk[:remaining])
                            if len(chunk) > remaining:
                                truncated = True
                                break
                        content_type = response.headers.get("content-type", "").lower()
                        if "text" in content_type or "json" in content_type:
                            preview = content.decode(response.encoding or "utf-8", errors="replace")
                            truncated = truncated or len(preview) > 50_000
                            output = preview[:50_000]
                        else:
                            output = f"<{'at least ' if truncated else ''}{len(content)} binary bytes>"
                        return json.dumps({
                            "status": response.status_code, "headers": dict(response.headers), "body": output,
                            **({"truncated": True} if truncated else {}),
                        }, ensure_ascii=False)
                finally:
                    await response.aclose()
                    client.cookies.clear()
                destination = httpx.URL(urljoin(str(url), location))
                if response.status_code == 303 and method != "HEAD" or (
                    response.status_code in {301, 302} and method not in {"GET", "HEAD"}
                ):
                    method = "GET"
                    body = None
                if (url.scheme, url.netloc) != (destination.scheme, destination.netloc):
                    if method not in {"GET", "HEAD"} or body is not None:
                        raise PermissionError("HTTP redirect changes the origin of a request with side effects or a body")
                    headers.clear()
                url = destination
        raise ValueError("Too many HTTP redirects")

    async def _validate_public_url(self, url: str) -> str:
        parsed = httpx.URL(url)
        if parsed.scheme not in {"http", "https"} or not parsed.host or parsed.userinfo:
            raise ValueError("Only public http(s) URLs are allowed")
        host = parsed.raw_host.decode("ascii")
        if not self.settings.http_allow_private_network and (
            host.rstrip(".") in {"localhost", "localhost.localdomain"} or host.rstrip(".").endswith(".local")
        ):
            raise PermissionError("Local network URLs are not allowed")
        try:
            addresses = await asyncio.get_running_loop().getaddrinfo(
                host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM,
            )
        except OSError as exc:
            raise ValueError(f"Cannot resolve host: {host}") from exc
        ips = [ipaddress.ip_address(address[4][0]) for address in addresses]
        if not ips:
            raise ValueError(f"Cannot resolve host: {host}")
        if not self.settings.http_allow_private_network:
            for ip in ips:
                if isinstance(ip, ipaddress.IPv6Address):
                    if ip.is_site_local or ip.sixtofour or ip.teredo or ip in ipaddress.ip_network("64:ff9b::/96"):
                        raise PermissionError("Private or reserved network addresses are not allowed")
                    ip = ip.ipv4_mapped or ip
                if ip.is_global and not (ip.is_multicast or ip.is_reserved):
                    continue
                raise PermissionError("Private or reserved network addresses are not allowed")
        return str(ips[0])
