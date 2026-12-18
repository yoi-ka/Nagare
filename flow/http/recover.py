"""直接经由 as29s / Zzl0ze RPC 恢复下载已生成视频并校验 MP4 字节。"""

from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import Page

from core import WireFormatError, get_logger, validate_job_id

from ..browser import (
    get_signed_media,
    is_allowed_download_host,
    retry_the_recovery_hint,
)
from .rpc import fetch_media_record

log = get_logger(__name__)

SIGNED_URL_WAIT_S = 45.0
_ROUTE = "batchexecute:as29s"


@dataclass(frozen=True)
class RecoveredClip:
    media_id: str
    workflow_id: str
    path: Path
    bytes: int


async def _fetch_verified(
    page: Page, *, url: str, expected: int | None, media_id: str
) -> bytes:
    """GET 签名 URL 并校验 MP4 魔数与字节大小。"""
    if not is_allowed_download_host(url):
        raise WireFormatError(
            detail=(
                "refusing to download from "
                f"{urlsplit(url).hostname!r} (not an allowed Google host)"
            ),
            route=_ROUTE,
        )
    resp = await get_signed_media(
        page,
        url,
        media_id=media_id,
        route="flow-content.google",
        max_redirects=0,
        remediation=retry_the_recovery_hint(media_id),
    )
    if resp.status >= 300:
        raise WireFormatError(
            detail=f"signed media URL returned HTTP {resp.status}",
            status=resp.status,
            route="flow-content.google",
            remediation_hint=(
                "Flow's signed link may have expired. Re-run this command to fetch a fresh link."
            ),
        )
    body = await resp.body()
    verify_mp4_bytes(body, expected=expected, media_id=media_id)
    return body


async def read_clip(
    page: Page, *, project_id: str, media_id: str, wait_s: float = SIGNED_URL_WAIT_S
) -> tuple[str, bytes]:
    """经 as29s（必要时经 Zzl0ze 反查）获取签名链接并下载校验视频。"""
    del wait_s
    info = await fetch_media_record(page, project_id, media_id)
    if not info.video_url:
        raise WireFormatError(
            detail=f"Flow returned no signed video URL for {media_id!r} in project {project_id!r}.",
            remediation_hint="Check that the clip exists and is not in trash, then retry.",
            route=_ROUTE,
        )
    body = await _fetch_verified(
        page, url=info.video_url, expected=info.size_bytes, media_id=media_id
    )
    return info.workflow_id or info.media_id, body


async def recover_clip(
    page: Page,
    *,
    project_id: str,
    media_id: str,
    out_dir: Path,
    wait_s: float = SIGNED_URL_WAIT_S,
) -> RecoveredClip:
    """按 media_id 与 project_id 补下载视频到 out_dir。"""
    validate_job_id(media_id)
    workflow_id, body = await read_clip(
        page, project_id=project_id, media_id=media_id, wait_s=wait_s
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{media_id}.mp4"
    path.write_bytes(body)
    log.info(
        "direct.recover_download",
        media_id=media_id,
        workflow_id=workflow_id,
        path=str(path),
        bytes=len(body),
    )
    return RecoveredClip(
        media_id=media_id, workflow_id=workflow_id, path=path, bytes=len(body)
    )


def verify_mp4_bytes(body: bytes, *, expected: int | None, media_id: str) -> None:
    """校验 MP4 ftyp 魔数与预期字节数。"""
    if len(body) < 8 or body[4:8] != b"ftyp":
        raise WireFormatError(
            detail=(
                f"media URL for {media_id} did not return an MP4 "
                f"(ftyp magic); got {body[:4].hex()} ({len(body)} B)"
            ),
            route=_ROUTE,
        )
    if expected is not None and len(body) != expected:
        raise WireFormatError(
            detail=(
                f"{media_id} downloaded {len(body)} B but Flow reports "
                f"{expected} B — refusing partial or transcoded file"
            ),
            route=_ROUTE,
        )
