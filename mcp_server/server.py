# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""MCP 服务器核心：实例配置、工具裁剪策略、stdout 隔离与 stdio 入口。"""

import asyncio
import json
import os
import sys
from collections.abc import Iterable
from typing import Any, cast

from mcp.server import MCPServer
from mcp.server.caching import CacheableMethod, CacheHint
from mcp.server.mcpserver.context import Context
from mcp.types import CallToolResult, InputRequiredResult, TextContent

from auth import FlowSessionOutcome
from core import get_logger, get_settings, outcome_members, reset_settings
from services import flow_service

from ._texts import SERVER_INSTRUCTIONS
from .tasks import TasksExtension

log = get_logger()

SERVER_NAME = "nagare"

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
    "music_video",
)

TOOL_GROUPS: dict[str, tuple[str, ...]] = {
    "system": ("auth_status", "get_credits", "list_models", "project"),
    "image": ("generate_image", "upscale_image", "image_svg", "image_layers"),
    "video": ("generate_video", "upscale_video", "extend_video", "edit_video"),
    "music": (
        "generate_music",
        "edit_music",
        "music_stems",
        "music_clips",
        "music_ingredients",
        "music_video",
    ),
    "character": ("character",),
    "media": ("media",),
}

# 跨进程锁等待秒数（MCP 客户端无法像人工那样立即重试）
MCP_LEASE_WAIT_SECONDS = "180"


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
    name=SERVER_NAME,
    instructions=SERVER_INSTRUCTIONS,
    cache_hints=_CACHE_HINTS,
    extensions=[tasks_extension],
)


def configure_utf8_pipes() -> None:
    """Windows 下将 stdin/stdout/stderr 切为 UTF-8，避免中文 prompt 乱码。"""
    if sys.platform == "win32":
        for stream_name in ("stdin", "stdout", "stderr"):
            stream = getattr(sys, stream_name)
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")


def apply_mcp_lease_wait_default() -> None:
    """未显式配置 lease_wait_seconds 时应用 MCP 默认等待时间。"""
    if "lease_wait_seconds" in get_settings().model_fields_set:
        return
    os.environ["NAGARE_LEASE_WAIT_SECONDS"] = MCP_LEASE_WAIT_SECONDS
    reset_settings()


def no_spend_active() -> bool:
    """检查是否启用了 NAGARE_NO_SPEND 模式。"""
    value = os.environ.get("NAGARE_NO_SPEND", "").strip().lower()
    return value not in ("", "0", "false", "off", "no", "n", "f")


def _remove_tools(names: Iterable[str]) -> list[str]:
    from mcp.server.mcpserver.exceptions import ToolError

    removed: list[str] = []
    for name in names:
        try:
            server.remove_tool(name)
        except ToolError:
            continue
        removed.append(name)
    return removed


def register_surfaces() -> None:
    """导入 tools 与 resources 触发注册，并按 no-spend / 工具分组配置裁剪。"""
    from . import resources as _resources
    from . import tools as _tools

    _ = (_resources, _tools)

    if no_spend_active():
        if removed := _remove_tools(SPEND_TOOLS):
            log.info("mcp.no_spend_active", removed=removed)

    disabled = get_settings().disabled_tool_groups
    if disabled:
        targets = (name for group in disabled for name in TOOL_GROUPS[group])
        removed = _remove_tools(targets)
        log.info("mcp.tool_groups_disabled", disabled=list(disabled), removed=removed)


async def run_stdio() -> None:
    """以 stdio 传输启动 MCP 服务器。"""
    from mcp.server.stdio import stdio_server

    apply_mcp_lease_wait_default()
    configure_utf8_pipes()

    log.info("mcp.server.starting", transport="stdio", name=SERVER_NAME)

    register_surfaces()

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


def main_stdio() -> None:
    """Synchronous wrapper for ``run_stdio`` — called by Click."""
    asyncio.run(run_stdio())
