# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Nagare MCP server — exposes Google Flow tools via Model Context Protocol.

Entry points:
    - ``nagare mcp run``  — stdio transport
    - ``nagare serve``    — Streamable HTTP transport
"""

from ._http import main_http
from .server import main_stdio

__all__ = [
    "main_http",
    "main_stdio",
]
