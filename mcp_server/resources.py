# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""MCP 静态与动态只读资源。"""

import json

from core import get_settings
from services import flow_service

from .server import SPEND_TOOLS, no_spend_active, server


@server.resource(
    uri="nagare://docs/mcp-guide",
    name="MCP Agent Guide",
    description="Usage guide for Nagare MCP tools.",
)
async def mcp_guide() -> str:
    """返回 MCP 使用指南（反映 no-spend 与 disabled_tool_groups）。"""
    disabled_groups = set(get_settings().disabled_tool_groups)
    no_spend = no_spend_active()

    lines = [
        "- `auth_status` / `get_credits`: probe session health, check balances, or query spend history (`history_only=true`, `since`/`until`, or `nagare://credits/history`).",
        "- `list_models`: inspect models, aspects, reference caps, durations, and credit costs.",
        "- `project`: list, create, rename, or delete Flow projects (credit-free).",
    ]
    if "character" not in disabled_groups:
        lines.append(
            "- `character`: list, inspect voices, show, or create Flow characters."
        )
    if "image" not in disabled_groups:
        if no_spend:
            lines.append("- `upscale_image`: upscale an existing Flow image to 2k or 4k.")
        else:
            lines.append(
                "- `generate_image` / `upscale_image`: generate 1-4 images or upscale to 2k/4k."
            )
            lines.append(
                "- `image_svg` / `image_layers`: generate/download layered SVGs or decompose an image into raster layers."
            )
    if "video" not in disabled_groups and not no_spend:
        lines.append(
            "- `generate_video`: generate video (`t2v`/`i2v`/`r2v`; `9:16`/`16:9`); set `max_credits` to cap billed quotes."
        )
        lines.append(
            "- `upscale_video` / `extend_video` / `edit_video`: upscale/export, extend, or edit videos or clip UUIDs."
        )
    if "music" not in disabled_groups:
        if no_spend:
            lines.append(
                "- `music_clips`: list, inspect, download, rename, or delete Flow Music clips."
            )
        else:
            lines.append(
                "- `generate_music` / `edit_music` / `music_stems` / `music_clips`: generate, edit, split stems, or manage Flow Music clips."
            )
    if "media" not in disabled_groups:
        lines.append("- `media`: download, trash, or restore Flow media items.")

    header = ["# Nagare MCP Guide" + (" (no-spend mode)" if no_spend else ""), ""]
    if no_spend:
        disabled = ", ".join(f"`{name}`" for name in SPEND_TOOLS)
        header.append(
            f"Credit-spending tools ({disabled}) are disabled in no-spend mode. Restart without `NAGARE_NO_SPEND` to enable them."
        )
        header.append("")
    if disabled_groups:
        header.append(
            f"Disabled tool groups: {', '.join(f'`{g}`' for g in sorted(disabled_groups))}."
        )
        header.append("")
    header.append("Available tools:")
    return "\n".join([*header, *lines, "", "Rate limit: token bucket of capacity 8 (refills 1 token every 20s)."]) + "\n"


@server.resource(
    uri="capabilities://self",
    name="Capabilities",
    description="Server capability matrix (yes/no/partial/unknown); local only.",
    mime_type="application/json",
)
async def capabilities_self() -> str:
    """返回当前服务的能力矩阵 JSON。"""
    return json.dumps(flow_service.capabilities(no_spend=no_spend_active()), indent=2)


@server.resource(
    uri="nagare://credits/history",
    name="Credit Spend History",
    description="Recent local Flow credit spend records; local only.",
    mime_type="application/json",
)
async def credits_history() -> str:
    """返回本地 JSONL 消费账本最近记录。"""
    return json.dumps(
        flow_service.credit_history(limit=50), indent=2, ensure_ascii=False
    )
