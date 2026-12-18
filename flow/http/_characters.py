"""直连角色图片槽位上传 (maseQ) 与孤儿实体错误标注。"""

from collections.abc import Callable
from pathlib import Path

from playwright.async_api import Page

from core import GFlowError, WireFormatError

from ..protocol import UPLOAD_IMAGE_RPC, parse_bound_upload, parse_frames
from ._images import send_image_upload
from .submit_policy import RecaptchaTokenSource


async def upload_character_image_direct(
    *,
    tokens: RecaptchaTokenSource,
    page: Page,
    project_id: str,
    entity_id: str,
    slot: int,
    path: Path | None = None,
    image_bytes: bytes | None = None,
    filename: str | None = None,
    armed_page: Callable[[], Page] | None = None,
) -> tuple[str, str]:
    """直连上传图片并绑定到角色槽位（0=头像，1=全身像），返回 ``(workflow_id, media_id)``。"""
    _, response_text = await send_image_upload(
        tokens=tokens,
        page=page,
        project_id=project_id,
        path=path,
        image_bytes=image_bytes,
        filename=filename,
        entity_slot=(entity_id, slot),
        armed_page=armed_page,
    )
    frames = [p for r, p in parse_frames(response_text) if r == UPLOAD_IMAGE_RPC]
    if not frames:
        raise WireFormatError(
            detail=f"direct {UPLOAD_IMAGE_RPC} upload returned no frame",
            route=f"batchexecute:{UPLOAD_IMAGE_RPC}",
        )
    return parse_bound_upload(frames[0], entity_id=entity_id)


def mark_character_orphan(
    exc: GFlowError, *, entity_id: str, project_id: str
) -> GFlowError:
    """标注已创建实体后的后续失败，避免调用方盲目重试创建重复角色。"""
    prefix = (
        f"Character {entity_id} was already created in project {project_id}; "
        f"check character_list before retrying."
    )
    exc.remediation_hint = f"{prefix} {exc.remediation_hint or ''}".strip()
    exc.retryable = False
    exc.next_action = "reconcile"
    return exc
