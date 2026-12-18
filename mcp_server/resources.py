# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""MCP 静态与动态只读资源。"""

import json

from services import flow_service

from .server import SPEND_TOOLS, no_spend_active, server


@server.resource(
    uri="nagare://docs/mcp-guide",
    name="MCP Agent Guide",
    description="Usage guide for Nagare MCP tools.",
)
async def mcp_guide() -> str:
    """返回 MCP 使用指南（no-spend 模式下不列扣费工具）。"""
    if no_spend_active():
        disabled = ", ".join(f"`{name}`" for name in SPEND_TOOLS)
        return f"""\
# Nagare MCP Guide (no-spend mode)

Credit-spending tools ({disabled}) are disabled in no-spend mode.
Restart the server without `NAGARE_NO_SPEND` to enable them.

Available tools (credit-free):
- `auth_status` / `get_credits`: probe session health and check credit balance.
- `list_models`: list models, aspects, reference caps, durations, and credit costs.
- `project`: list, create, rename, or delete Flow projects.
- `character_list` / `character_voices` / `character_show` /
  `character_create`: inspect or create Flow characters.
- `upscale_image`: upscale an existing Flow image to 2k or 4k.
- `download_media` / `media_trash` / `media_restore`:
  recover, trash, or restore Flow media items.
"""
    return """\
# Nagare MCP Guide

Use the registered MCP tools rather than shell commands:

- `auth_status` / `get_credits`: probe session health and check credit balance.
- `list_models`: inspect models, aspects, reference caps, durations, and credit costs.
- `project`: list, create, rename, or delete Flow projects (credit-free).
- `character_list` / `character_voices` / `character_show` /
  `character_create`: inspect or create Flow characters.
- `generate_image` / `upscale_image`: generate 1-4 images or upscale to 2k/4k.
- `image_svg` / `image_layers`:
  generate/download layered SVGs or decompose an image into raster layers.
- `generate_video`:
  generate video (`t2v`/`i2v`/`r2v`; `9:16`/`16:9`); set `max_credits` to cap billed quotes.
- `upscale_video` / `extend_video` / `edit_video`:
  upscale/export, extend, or edit videos or clip UUIDs.
- `download_media` / `media_trash` / `media_restore`:
  recover, trash, or restore Flow media items.

Rate limit: token bucket of capacity 8 (refills 1 token every 20s).
"""


@server.resource(
    uri="capabilities://self",
    name="Capabilities",
    description="Server capability matrix (yes/no/partial/unknown); local only.",
    mime_type="application/json",
)
async def capabilities_self() -> str:
    """返回当前服务的能力矩阵 JSON。"""
    return json.dumps(flow_service.capabilities(no_spend=no_spend_active()), indent=2)
