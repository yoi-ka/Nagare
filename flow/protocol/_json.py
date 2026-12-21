"""Shared JSON list navigation and URL helpers for Flow wire codecs."""

import re
from typing import Any, cast

_ASB_URL_RE = re.compile(r"^(https://[^/?#]+/asb/[^/?#=]+)(?:=[A-Za-z0-9_-]+)?$")


def as_list(node: object) -> list[Any] | None:
    return cast("list[Any]", node) if isinstance(node, list) else None


def at(node: object, *path: int) -> Any:
    current: Any = node
    for i in path:
        items = as_list(current)
        if items is None or i >= len(items):
            return None
        current = items[i]
    return current


def https_url(value: Any) -> str | None:
    return value if isinstance(value, str) and value.startswith("https://") else None


def full_size_media_url(url: str) -> str:
    """将 Flow /asb/ 图片链接归一化为 =s0 原图地址。"""
    match = _ASB_URL_RE.match(url)
    return f"{match.group(1)}=s0" if match else url
