"""Minimal async Server-Sent Events parser for Flow Music streams."""

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class SSEEvent:
    event: str
    data: Any
    id: str | None = None


def _decode_data(data_lines: list[str]) -> Any:
    text = "\n".join(data_lines)
    try:
        return json.loads(text)
    except ValueError:
        return text


async def parse_sse(lines: AsyncIterator[str]) -> AsyncIterator[SSEEvent]:
    """将按行读取的 SSE 文本流解析为 SSEEvent。"""
    event = "message"
    data_lines: list[str] = []
    ev_id: str | None = None
    async for raw in lines:
        line = raw.rstrip("\r\n")
        if line == "":
            if data_lines:
                yield SSEEvent(event=event, data=_decode_data(data_lines), id=ev_id)
            event = "message"
            data_lines = []
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "event":
            event = value
        elif field == "data":
            data_lines.append(value)
        elif field == "id":
            ev_id = value
    if data_lines:
        yield SSEEvent(event=event, data=_decode_data(data_lines), id=ev_id)
