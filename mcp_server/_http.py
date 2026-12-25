# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""MCP Streamable HTTP 传输：鉴权与日志中间件、端口预绑定及 uvicorn 启动。"""

import asyncio
import errno
import hmac
import json
import logging
import os
import socket
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any, cast

from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from core import DEFAULT_PORT, ConfigurationError, get_logger, get_settings
from services import flow_service

from .server import (
    SERVER_NAME,
    apply_mcp_lease_wait_default,
    configure_utf8_pipes,
    register_surfaces,
    server,
)

log = get_logger()

HTTP_PATH = "/mcp"
_QUIET_RPC_METHODS = frozenset({"ping", "tools/list"})


def _parse_rpc_activity(body: bytes) -> tuple[bool, str | None]:
    """提取 JSON-RPC 方法名并识别心跳/探活请求（ping、tools/list）。"""
    try:
        parsed = json.loads(body)
    except Exception:
        return (False, None)

    items = [parsed] if isinstance(parsed, dict) else parsed
    if not isinstance(items, list):
        return (False, None)

    methods: list[str] = []
    labels: list[str] = []
    for item in cast("list[Any]", items):
        if not isinstance(item, dict):
            continue
        item_dict = cast("dict[str, Any]", item)
        method = item_dict.get("method")
        if not isinstance(method, str) or not method:
            continue
        methods.append(method)
        label = method
        if method == "tools/call":
            params = item_dict.get("params")
            if isinstance(params, dict):
                tool_name = cast("dict[str, Any]", params).get("name")
                if isinstance(tool_name, str) and tool_name:
                    label = f"tools/call({tool_name})"
        labels.append(label)

    if not methods:
        return (False, None)
    return (all(m in _QUIET_RPC_METHODS for m in methods), ", ".join(labels))


async def _buffer_http_body(receive: Receive) -> tuple[bytes, Receive]:
    chunks: list[bytes] = []
    tail: list[Message] = []
    disconnected = False

    while True:
        message = await receive()
        msg_type = message["type"]
        if msg_type == "http.disconnect":
            disconnected = True
            tail.append(message)
            break
        if msg_type == "http.request":
            chunk = message.get("body", b"")
            if chunk:
                chunks.append(chunk)
            if not message.get("more_body", False):
                break
        else:
            tail.append(message)

    body = b"".join(chunks)
    queue: list[Message] = []
    if body or not disconnected:
        queue.append({"type": "http.request", "body": body, "more_body": False})
    queue.extend(tail)

    async def replay_receive() -> Message:
        if queue:
            return queue.pop(0)
        return await receive()

    return body, replay_receive


class _AccessLogMiddleware:
    """记录 HTTP 请求日志并把成功的 ping/tools/list 探活降到 DEBUG。"""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app
        self._log = logging.getLogger("nagare.http")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        method = str(scope.get("method", ""))
        path = str(scope.get("path", ""))
        is_quiet = False
        rpc_label: str | None = None
        downstream_receive = receive

        if method == "POST" and path == HTTP_PATH:
            body, downstream_receive = await _buffer_http_body(receive)
            is_quiet, rpc_label = _parse_rpc_activity(body)

        status = 500

        async def capture_send(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message["status"])
            await send(message)

        try:
            await self._app(scope, downstream_receive, capture_send)
        finally:
            label = f"{method} {path}" + (f" {rpc_label}" if rpc_label else "") + f" -> {status}"
            if is_quiet and status < 400:
                self._log.debug(label)
            elif status >= 500:
                self._log.error(label)
            else:
                self._log.info(label)


class _BearerAuthMiddleware:
    """校验 HTTP 请求的 Authorization: Bearer <token>（纯 ASGI 避免流式缓冲）。"""

    def __init__(self, app: ASGIApp, token: str) -> None:
        self._app = app
        self._expected = token.encode("utf-8")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        scheme, _, presented = (
            Headers(scope=scope).get("authorization", "").partition(" ")
        )
        if scheme.lower() != "bearer" or not hmac.compare_digest(
            presented.encode("utf-8"), self._expected
        ):
            challenge = {"WWW-Authenticate": 'Bearer realm="nagare"'}
            response: Response = PlainTextResponse(
                "Unauthorized", status_code=401, headers=challenge
            )
            await response(scope, receive, send)
            return
        await self._app(scope, receive, send)


def _socket_bind_error(exc: OSError, host: str, port: int) -> ConfigurationError:
    winerror = getattr(exc, "winerror", None)
    if exc.errno == errno.EADDRINUSE or winerror == 10048:
        return ConfigurationError(
            f"Port {port} on {host} is already in use. "
            "Stop the conflicting process or pass --port / set NAGARE_PORT."
        )
    if exc.errno == errno.EACCES or winerror == 10013:
        return ConfigurationError(
            f"Port {port} on {host} is reserved or denied by the OS. "
            "Pass --port or set NAGARE_PORT to another port."
        )
    return ConfigurationError(
        f"Cannot bind {host}:{port} ({exc}). Check --host / --port or NAGARE_PORT."
    )


def _bind_listen_sockets(host: str, port: int) -> list[socket.socket]:
    """预绑定监听 socket，避免端口冲突在异步启动后才暴露。"""
    try:
        infos = list(
            dict.fromkeys(
                socket.getaddrinfo(
                    host,
                    port,
                    type=socket.SOCK_STREAM,
                    flags=socket.AI_PASSIVE,
                )
            )
        )
    except OSError as exc:
        raise ConfigurationError(
            f"Cannot bind {host}:{port} ({exc}). Check --host / --port or NAGARE_PORT."
        ) from exc

    sockets: list[socket.socket] = []
    reuse_addr = os.name == "posix" and sys.platform != "cygwin"
    try:
        for af, socktype, proto, _canonname, sa in infos:
            sock = socket.socket(af, socktype, proto)
            try:
                if reuse_addr:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if af == socket.AF_INET6 and hasattr(socket, "IPV6_V6ONLY"):
                    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                sock.bind(sa)
            except OSError as exc:
                sock.close()
                if exc.errno == errno.EADDRNOTAVAIL:
                    continue
                raise _socket_bind_error(exc, host, port) from exc
            sockets.append(sock)
    except BaseException:
        for sock in sockets:
            sock.close()
        raise

    if not sockets:
        raise ConfigurationError(
            f"Cannot bind {host}:{port}. Check --host / --port or NAGARE_PORT."
        )
    return sockets


def build_app(
    *,
    host: str = "127.0.0.1",
    token: str | None = None,
) -> Starlette:
    """构建挂载在 /mcp 的 Streamable HTTP ASGI 应用。"""
    app = server.streamable_http_app(streamable_http_path=HTTP_PATH, host=host)
    app.add_middleware(_AccessLogMiddleware)
    if token is not None:
        # 插在最外层，先于 Host 校验返回 401
        app.add_middleware(_BearerAuthMiddleware, token=token)

    inner_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(a: Starlette) -> AsyncGenerator[Any]:
        async with inner_lifespan(a) as state:
            try:
                yield state
            finally:
                # 放在 lifespan 内，避免 uvicorn 退出信号直接杀进程跳过清理
                await flow_service.drain_tasks()

    app.router.lifespan_context = lifespan
    return app


async def run_http(host: str = "127.0.0.1", port: int = DEFAULT_PORT) -> None:
    """以 Streamable HTTP 启动 MCP 服务器。"""
    import uvicorn

    apply_mcp_lease_wait_default()
    configure_utf8_pipes()

    sockets = _bind_listen_sockets(host, port)
    try:
        logging.getLogger("nagare.server").info(
            f"Nagare MCP server listening on http://{host}:{port}{HTTP_PATH}"
        )
        secret = get_settings().daemon_token
        token = secret.get_secret_value() if secret else None

        log.info(
            "mcp.server.starting",
            transport="streamable-http",
            host=host,
            port=port,
            path=HTTP_PATH,
            name=SERVER_NAME,
        )
        if token:
            log.info("mcp.server.auth_enforced", host=host, scheme="bearer")
        else:
            log.warning(
                "mcp.server.auth_disabled",
                host=host,
                detail=(
                    "requests are unauthenticated; set NAGARE_DAEMON_TOKEN to require "
                    "an Authorization: Bearer header on every request"
                ),
            )

        register_surfaces()

        config = uvicorn.Config(
            build_app(host=host, token=token),
            host=host,
            port=port,
            log_level=server.settings.log_level.lower(),
            log_config=None,
            access_log=False,
        )
        await uvicorn.Server(config).serve(sockets=sockets)
    finally:
        for sock in sockets:
            sock.close()


def main_http(host: str = "127.0.0.1", port: int = DEFAULT_PORT) -> None:
    """Synchronous wrapper for ``run_http`` — called by Click."""
    asyncio.run(run_http(host=host, port=port))
