# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""MCP 静态与动态只读资源。"""

import json

from core import get_settings
from services import flow_service

from ._texts import RESOURCE_DESCRIPTIONS, SERVER_INSTRUCTIONS
from .server import SPEND_TOOLS, no_spend_active, server


@server.resource(
    uri="nagare://docs/mcp-guide",
    name="MCP Agent Guide",
    description=RESOURCE_DESCRIPTIONS["mcp_guide"],
)
async def mcp_guide() -> str:
    """返回 MCP 使用指南（反映 no-spend 与 disabled_tool_groups）。"""
    disabled_groups = set(get_settings().disabled_tool_groups)
    no_spend = no_spend_active()

    sections = ["# Nagare MCP Guide" + (" (no-spend mode)" if no_spend else "")]
    if no_spend:
        disabled = ", ".join(f"`{name}`" for name in SPEND_TOOLS)
        sections.append(
            f"Credit-spending tools ({disabled}) are disabled in no-spend mode. "
            "Restart without `NAGARE_NO_SPEND` to enable them."
        )
    if disabled_groups:
        groups = ", ".join(f"`{g}`" for g in sorted(disabled_groups))
        sections.append(f"Disabled tool groups: {groups}.")
    sections.append(SERVER_INSTRUCTIONS)
    return "\n\n".join(sections) + "\n"


@server.resource(
    uri="capabilities://self",
    name="Capabilities",
    description=RESOURCE_DESCRIPTIONS["capabilities"],
    mime_type="application/json",
)
async def capabilities_self() -> str:
    """返回当前服务的能力矩阵 JSON。"""
    return json.dumps(flow_service.capabilities(no_spend=no_spend_active()), indent=2)


@server.resource(
    uri="nagare://credits/history",
    name="Credit Spend History",
    description=RESOURCE_DESCRIPTIONS["credits_history"],
    mime_type="application/json",
)
async def credits_history() -> str:
    """返回本地 JSONL 消费账本最近记录。"""
    return json.dumps(
        flow_service.credit_history(limit=50), indent=2, ensure_ascii=False
    )
