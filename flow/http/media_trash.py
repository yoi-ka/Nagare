"""通过统一 RPC 底座在页面内执行媒体回收站与恢复 (pGCYOe)。"""

from typing import Any

from playwright.async_api import Page

from core import FlowApiError

from ..protocol import (
    TRASH_RPC,
    build_mutation_payload,
    parse_media_record,
    parse_mutation_response,
)
from .rpc import page_rpc


async def page_set_archived(
    page: Page, media_id: str, project_id: str, *, archived: bool
) -> dict[str, Any]:
    """执行 pGCYOe 移入回收站/恢复；若传入主 ID 导致 code=5 则经 as29s 取 workflow_id 重试。"""
    source_path = f"/project/{project_id}"
    target_id = media_id
    payload = build_mutation_payload(target_id, project_id, archived=archived)
    try:
        frame = await page_rpc(page, TRASH_RPC, payload, source_path=source_path)
    except FlowApiError as exc:
        if exc.code != 5:
            raise
        raw_info = await page_rpc(page, "as29s", [media_id], source_path=source_path)
        info = parse_media_record(raw_info)
        if (
            not info.workflow_id
            or info.workflow_id == media_id
            or (info.project_id and info.project_id != project_id)
        ):
            raise
        target_id = info.workflow_id
        retry_payload = build_mutation_payload(target_id, project_id, archived=archived)
        frame = await page_rpc(page, TRASH_RPC, retry_payload, source_path=source_path)
    return parse_mutation_response(
        frame, expected_media_id=target_id, archived=archived
    )
