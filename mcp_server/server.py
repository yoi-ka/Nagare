# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""MCP 服务器核心：实例配置、stdout 重定向与 stdio/HTTP 传输启动。"""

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

from mcp.server import MCPServer
from mcp.server.caching import CacheableMethod, CacheHint
from mcp.server.mcpserver.context import Context
from mcp.types import CallToolResult, InputRequiredResult, TextContent
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from auth import FlowSessionOutcome
from core import (
    DEFAULT_PORT,
    ConfigurationError,
    get_logger,
    get_settings,
    outcome_members,
    reset_settings,
)
from services import flow_service

from .tasks import TasksExtension

log = get_logger()

# ---------------------------------------------------------------------------
# Server instance
# ---------------------------------------------------------------------------

_SERVER_NAME = "nagare"

_SERVER_INSTRUCTIONS = """\
Discovery: call `list_models` for `model`/`resolution`/`duration`, `character(action="voices")` for `voice`, and `project(action="list")` for `project_id` before calling generate tools — do not guess values.
Output paths: leave `out_file` and `out_dir` unset by default and read the returned local paths; if set, paths must stay inside the configured output directory (no external absolute paths).
Projects: omitting `project_id`/`project_name` reuses the configured default project or the most recently active Flow project (creates one only if none exist).
Credits: Flow generate/upscale/edit tools return `credits_spent` and `credits_remaining` and append to a local monthly ledger (query via `get_credits(history_only=true, since/until=...)` or `nagare://credits/history`); configured `max_credits` is a hard ceiling that caller `max_credits` can only tighten.
Workflows & limits:
- Character-consistent video: prefer two steps — generate and inspect keyframes with `generate_image`, then animate with `generate_video(mode="i2v")`.
- `i2v` prompts: do not use `@Name` mentions; describe the subject's visual traits directly.
- Concurrency: run `generate_image` and `image_layers` serially to avoid Flow timeouts and rate/risk throttling.
- `upscale_video`: match the upsampler to the source video's model family (do not apply `veo_3_1_upsampler_*` to `macaron_cookie` outputs).
- Async (`wait=false`): `tasks/get` and `tasks/cancel` are MCP JSON-RPC protocol methods (`io.modelcontextprotocol/tasks` extension), not MCP tools; keep default `wait=true` unless your client natively supports them.\
"""

#: Streamable-HTTP mount path. ``/mcp`` is the SDK and ecosystem default.
HTTP_PATH = "/mcp"

_HOUR_MS = 60 * 60 * 1000
_FIVE_MIN_MS = 5 * 60 * 1000

# 列表接口按进程生命周期稳定，可长缓存；resources/read 可能读磁盘动态变化
_CACHE_HINTS: dict[CacheableMethod, CacheHint] = {
    "tools/list": CacheHint(ttl_ms=_HOUR_MS, scope="private"),
    "resources/list": CacheHint(ttl_ms=_HOUR_MS, scope="private"),
    "resources/templates/list": CacheHint(ttl_ms=_HOUR_MS, scope="private"),
    "resources/read": CacheHint(ttl_ms=_FIVE_MIN_MS, scope="private"),
}

_TOOL_FAILURES = frozenset({"error", "failed", "rate_limited", "invalid_tools"})
_AUTH_FAILURES = frozenset(
    {o.value for o in FlowSessionOutcome if o is not FlowSessionOutcome.AUTHENTICATED}
    | {"throttled"}
)
FAILURE_STATUSES: frozenset[str] = _TOOL_FAILURES | _AUTH_FAILURES


def is_failure(envelope: object) -> bool:
    """判断工具返回信封的 status 是否表示失败。"""
    if not isinstance(envelope, dict):
        return False
    status = cast("dict[str, Any]", envelope).get("status")
    return isinstance(status, str) and status in FAILURE_STATUSES


tasks_extension = TasksExtension()


class NagareMCPServer(MCPServer):
    """在调用前拦截未知参数，并在工具返回失败状态时自动标记 ``isError=true``。"""

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        context: Context[Any, Any] | None = None,
    ) -> CallToolResult | InputRequiredResult:
        tool = self._tool_manager.get_tool(name)  # type: ignore[attr-defined]
        if tool is not None and isinstance(arguments, dict):
            allowed = set(tool.parameters.get("properties", ()))
            unknown = sorted(k for k in arguments if k not in allowed)
            if unknown:
                payload: dict[str, Any] = {
                    "status": "error",
                    "error": {
                        "type": "urn:nagare:error:bad-parameter",
                        "title": "Unknown Arguments",
                        "status": 400,
                        "detail": (
                            f"Tool {name!r} received unrecognized argument(s): "
                            f"{', '.join(unknown)}. Allowed: {', '.join(sorted(allowed))}."
                        ),
                        **outcome_members("no", "fix_input"),
                    },
                }
                return CallToolResult(
                    content=[TextContent(type="text", text=json.dumps(payload, indent=2))],
                    structured_content=payload,
                    is_error=True,
                )
        result = await super().call_tool(name, arguments, context)
        if (
            isinstance(result, CallToolResult)
            and not result.is_error
            and is_failure(result.structured_content)
        ):
            return result.model_copy(update={"is_error": True})
        return result


server = NagareMCPServer(
    name=_SERVER_NAME,
    instructions=_SERVER_INSTRUCTIONS,
    cache_hints=_CACHE_HINTS,
    extensions=[tasks_extension],
)

# ---------------------------------------------------------------------------
# Stdout isolation
# ---------------------------------------------------------------------------


def _configure_utf8_pipes() -> None:
    """Ensure stdin/stdout use UTF-8 encoding on Windows.

    Windows consoles default to cp1252 or similar, causing mojibake
    on non-ASCII prompt strings in JSON-RPC messages.
    """
    if sys.platform == "win32":
        for stream_name in ("stdin", "stdout", "stderr"):
            stream = getattr(sys, stream_name)
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


# --no-spend 模式下会隐藏的扣费生成工具
SPEND_TOOLS = (
    "generate_image",
    "image_svg",
    "image_layers",
    "generate_video",
    "upscale_video",
    "extend_video",
    "edit_video",
    "generate_music",
    "edit_music",
    "music_stems",
)

# 跨进程锁等待秒数（MCP 客户端无法像人工那样立即重试）
MCP_LEASE_WAIT_SECONDS = "180"


def _apply_mcp_lease_wait_default() -> None:
    """未显式配置 lease_wait_seconds 时应用 MCP 默认等待时间。"""
    if "lease_wait_seconds" in get_settings().model_fields_set:
        return
    os.environ["NAGARE_LEASE_WAIT_SECONDS"] = MCP_LEASE_WAIT_SECONDS
    reset_settings()


def no_spend_active() -> bool:
    """检查是否启用了 NAGARE_NO_SPEND 模式。"""
    value = os.environ.get("NAGARE_NO_SPEND", "").strip().lower()
    return value not in ("", "0", "false", "off", "no", "n", "f")


def _apply_no_spend_policy() -> None:
    """no-spend 模式下从注册表移除扣费工具。"""
    if not no_spend_active():
        return
    from mcp.server.mcpserver.exceptions import ToolError

    removed: list[str] = []
    for name in SPEND_TOOLS:
        try:
            server.remove_tool(name)
        except ToolError:
            continue
        removed.append(name)
    if removed:
        log.info("mcp.no_spend_active", removed=removed)


TOOL_GROUPS: dict[str, tuple[str, ...]] = {
    "system": ("auth_status", "get_credits", "list_models", "project"),
    "image": ("generate_image", "upscale_image", "image_svg", "image_layers"),
    "video": ("generate_video", "upscale_video", "extend_video", "edit_video"),
    "music": ("generate_music", "edit_music", "music_stems", "music_clips"),
    "character": ("character",),
    "media": ("media",),
}


def _apply_tool_groups_policy() -> None:
    """按 disabled_tool_groups 配置移除要排除的工具分组（system 始终保留）。"""
    disabled = get_settings().disabled_tool_groups
    if not disabled:
        return
    from mcp.server.mcpserver.exceptions import ToolError

    removed: list[str] = []
    for group in disabled:
        for name in TOOL_GROUPS[group]:
            try:
                server.remove_tool(name)
            except ToolError:
                continue
            removed.append(name)
    log.info("mcp.tool_groups_disabled", disabled=list(disabled), removed=removed)


def _register_surfaces() -> None:
    """导入 tools 与 resources 以触发装饰器注册。"""
    from . import resources as _resources
    from . import tools as _tools

    _ = (_resources, _tools)
    _apply_no_spend_policy()
    _apply_tool_groups_policy()


# ---------------------------------------------------------------------------
# HTTP transports — app construction + request auth
# ---------------------------------------------------------------------------


_QUIET_RPC_METHODS = frozenset({"ping", "tools/list"})


def _parse_rpc_activity(body: bytes) -> tuple[bool, str | None]:
    """提取 JSON-RPC 方法名并识别心跳/探活请求（ping、tools/list）。"""
    try:
        parsed = json.loads(body)
    except Exception:
        return (False, None)

    items: list[Any]
    if isinstance(parsed, dict):
        items = [parsed]
    elif isinstance(parsed, list):
        items = cast("list[Any]", parsed)
    else:
        return (False, None)

    methods: list[str] = []
    labels: list[str] = []
    for item in items:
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
            chunks: list[bytes] = []
            buffered_messages: list[Message] = []
            disconnected = False

            while True:
                message = await receive()
                msg_type = message["type"]
                if msg_type == "http.disconnect":
                    disconnected = True
                    buffered_messages.append(message)
                    break
                if msg_type == "http.request":
                    chunk = message.get("body", b"")
                    if chunk:
                        chunks.append(chunk)
                    if not message.get("more_body", False):
                        break
                else:
                    buffered_messages.append(message)

            body = b"".join(chunks)
            is_quiet, rpc_label = _parse_rpc_activity(body)

            if not disconnected and not buffered_messages:
                replayed = False

                async def replay_receive() -> Message:
                    nonlocal replayed
                    if not replayed:
                        replayed = True
                        return {"type": "http.request", "body": body, "more_body": False}
                    return await receive()

                downstream_receive = replay_receive
            else:
                queue: list[Message] = []
                if body or not disconnected:
                    queue.append({"type": "http.request", "body": body, "more_body": False})
                queue.extend(buffered_messages)

                async def replay_receive_with_tail() -> Message:
                    if queue:
                        return queue.pop(0)
                    return await receive()

                downstream_receive = replay_receive_with_tail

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
        # ``lifespan`` (and any future websocket scope) is not a request and
        # carries no headers — passing it through is what keeps the session
        # manager's startup/shutdown running.
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        scheme, _, presented = (
            Headers(scope=scope).get("authorization", "").partition(" ")
        )
        # RFC 9110: the auth scheme is case-insensitive. ``compare_digest`` is
        # reached through the module so the comparison stays constant-time and
        # the call site stays observable.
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


def build_app(
    *,
    host: str = "127.0.0.1",
    token: str | None = None,
) -> Starlette:
    """Build the ASGI app for Streamable HTTP at :data:`HTTP_PATH`."""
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


def _daemon_token() -> str | None:
    """The configured daemon token, unwrapped from its ``SecretStr``."""
    token = get_settings().daemon_token
    return token.get_secret_value() if token else None


def _log_auth_posture(host: str, token: str | None) -> None:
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


def _bind_listen_sockets(host: str, port: int) -> list[socket.socket]:
    """Pre-bind listening sockets so port conflicts fail fast with a clear message."""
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
                if exc.errno == errno.EADDRINUSE or getattr(exc, "winerror", None) == 10048:
                    raise ConfigurationError(
                        f"Port {port} on {host} is already in use. "
                        "Stop the conflicting process or pass --port / set NAGARE_PORT."
                    ) from exc
                if exc.errno == errno.EACCES or getattr(exc, "winerror", None) == 10013:
                    raise ConfigurationError(
                        f"Port {port} on {host} is reserved or denied by the OS. "
                        "Pass --port or set NAGARE_PORT to another port."
                    ) from exc
                raise ConfigurationError(
                    f"Cannot bind {host}:{port} ({exc}). Check --host / --port or NAGARE_PORT."
                ) from exc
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


async def _serve(
    app: Starlette,
    *,
    host: str,
    port: int,
    sockets: list[socket.socket] | None = None,
) -> None:
    """Serve ``app`` with uvicorn, mirroring the SDK's own ``run_*_async``."""
    import uvicorn

    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level=server.settings.log_level.lower(),
        log_config=None,
        access_log=False,
    )
    await uvicorn.Server(config).serve(sockets=sockets)


async def run_stdio() -> None:
    """以 stdio 传输启动 MCP 服务器。"""
    from mcp.server.stdio import stdio_server

    _apply_mcp_lease_wait_default()
    _configure_utf8_pipes()

    log.info("mcp.server.starting", transport="stdio", name=_SERVER_NAME)

    _register_surfaces()

    mcp_server = server._lowlevel_server  # type: ignore[attr-defined]
    try:
        async with stdio_server() as (read_stream, write_stream):
            await mcp_server.run(
                read_stream,
                write_stream,
                mcp_server.create_initialization_options(),
            )
    finally:
        await flow_service.drain_tasks()


async def run_http(host: str = "127.0.0.1", port: int = DEFAULT_PORT) -> None:
    """以 Streamable HTTP 启动 MCP 服务器。"""
    _apply_mcp_lease_wait_default()
    _configure_utf8_pipes()

    sockets = _bind_listen_sockets(host, port)
    try:
        server_log = logging.getLogger("nagare.server")
        server_log.info(
            f"Nagare MCP server listening on http://{host}:{port}{HTTP_PATH}"
        )

        token = _daemon_token()

        log.info(
            "mcp.server.starting",
            transport="streamable-http",
            host=host,
            port=port,
            path=HTTP_PATH,
            name=_SERVER_NAME,
        )
        _log_auth_posture(host, token)

        _register_surfaces()

        await _serve(
            build_app(host=host, token=token),
            host=host,
            port=port,
            sockets=sockets,
        )
    finally:
        for sock in sockets:
            sock.close()


def main_stdio() -> None:
    """Synchronous wrapper for ``run_stdio`` — called by Click."""
    asyncio.run(run_stdio())


def main_http(host: str = "127.0.0.1", port: int = DEFAULT_PORT) -> None:
    """Synchronous wrapper for ``run_http`` — called by Click."""
    asyncio.run(run_http(host=host, port=port))
