"""直连图片超分 (SPrCad) 与视频超分/导出 (p0UkFb / QZasKb)。"""

import time
import uuid
from collections.abc import Callable
from typing import TypeGuard
from urllib.parse import urlsplit

from playwright.async_api import Page

from core import (
    FlowApiError,
    MediaDownloadError,
    WireFormatError,
    extension_from_magic,
    get_logger,
    mp4_track_dimensions,
)

from ..browser import get_signed_media, is_allowed_download_host
from ..protocol import (
    UNUSUAL_ACTIVITY_REASON,
    MediaRecordInfo,
    build_image_upscale_body,
    build_video_upscale_body,
    extract_upscaled_record,
    parse_gif_export_reply,
    parse_image_upscale_reply,
)
from ..schemas import TargetResolution
from ._gateway import SubmitAttempt
from ._video import (
    page_reader,
    poll_video,
    resolve_video_download,
)
from .recover import verify_mp4_bytes
from .route import VALID_VIDEO_SCALES, VideoUpscaleTarget
from .rpc import page_rpc, page_tokens
from .submit_policy import (
    DirectAttemptEnded,
    Indeterminate,
    RecaptchaTokenSource,
    SubmitOutcome,
)

__all__ = [
    "VALID_VIDEO_SCALES",
    "check_mp4_resolution",
    "fetch_signed_bytes",
    "run_direct_image_upscale",
    "run_direct_video_upscale",
]

log = get_logger(__name__)

_IMAGE_RECONCILE_HINT = (
    "Flow may have started this image upscale before the error. "
    "Check the project in Flow before retrying."
)
_VIDEO_RECONCILE_HINT = (
    "Flow may have accepted this video upscale before the error. "
    "Check the clip in Flow before retrying."
)
_SPRCAD = ("SPrCad", "IMAGE_GENERATION", "image upscale", _IMAGE_RECONCILE_HINT)
_P0UKFB = ("p0UkFb", "VIDEO_GENERATION", "video upscale", _VIDEO_RECONCILE_HINT)
_INVALID_ARGUMENT = 3
_POLL_TIMEOUT_S = 600.0
_4K_POLL_TIMEOUT_S = 360.0
_MIN_SHORT_SIDE = {"4k": 2160, "1080p": 1080, "720p": 720}


def check_mp4_resolution(video_bytes: bytes, scale: str) -> None:
    """校验导出 MP4 容器魔数与短边分辨率是否达到目标档位。"""
    if len(video_bytes) < 8 or video_bytes[4:8] != b"ftyp":
        raise WireFormatError(
            detail=f"{scale} export is not a valid MP4",
            route="batchexecute:p0UkFb",
            remediation_hint="Re-run the export; if it persists, inspect the clip in Flow.",
        )
    dims = mp4_track_dimensions(video_bytes)
    if dims is None:
        raise WireFormatError(
            detail=f"{scale} export: could not read MP4 track dimensions",
            route="batchexecute:p0UkFb",
            remediation_hint="Re-run the export; if it persists, inspect the clip in Flow.",
        )
    min_side = _MIN_SHORT_SIDE.get(scale)
    if min_side is not None and min(dims) < min_side:
        raise WireFormatError(
            detail=f"{scale} export returned {dims[0]}x{dims[1]}, smaller than {scale}",
            route="batchexecute:p0UkFb",
            remediation_hint="Re-run the export; check available resolutions in Flow.",
        )


def _flow_refused(outcome: SubmitOutcome) -> TypeGuard[Indeterminate]:
    return (
        isinstance(outcome, Indeterminate)
        and outcome.status == 200
        and bool(outcome.reasons)
        and outcome.code != _INVALID_ARGUMENT
        and UNUSUAL_ACTIVITY_REASON not in outcome.reasons
    )


def _unavailable(kind: str, media_id: str, scale: str, why: str | None) -> FlowApiError:
    rpcid = "SPrCad" if kind == "image" else "p0UkFb"
    return FlowApiError(
        detail=f"Flow refused {scale} {kind} upscale of {media_id} ({why or 'no reason given'})",
        route=f"batchexecute:{rpcid}",
        remediation_hint="Check available upscale options for this media in Google Flow.",
    )


async def fetch_signed_bytes(
    *,
    page: Page,
    url: str,
    media_id: str,
    route: str,
) -> bytes:
    if not is_allowed_download_host(url):
        raise WireFormatError(
            detail=f"Refusing download from disallowed host {urlsplit(url).hostname!r}",
            route=route,
        )
    resp = await get_signed_media(
        page,
        url,
        media_id=media_id,
        route=route,
        max_redirects=2,
        remediation="Re-run the command to fetch a fresh signed URL (0 credits).",
        retryable=False,
    )
    if resp.status != 200:
        raise MediaDownloadError(
            media_id=media_id,
            detail=f"Download answered HTTP {resp.status} for {media_id!r}",
            status=resp.status,
            route=route,
            retryable=False,
        )
    return await resp.body()


async def run_direct_image_upscale(
    *,
    tokens: RecaptchaTokenSource,
    page: Page,
    project_id: str,
    media_id: str,
    target_resolution: TargetResolution,
    armed_page: Callable[[], Page] | None = None,
    on_before_submit: Callable[[], None] | None = None,
) -> bytes:
    """执行直连图片超分 (SPrCad)，返回 PNG/JPEG 字节。"""
    started = time.perf_counter()
    source_path = f"/project/{project_id}"
    attempt = SubmitAttempt(_SPRCAD, tokens, on_before_submit=on_before_submit)

    async with attempt:
        target_page = armed_page() if armed_page is not None else page
        token = await attempt.mint()
        shell = await page_tokens(target_page, project_id, at="direct.SPrCad")
        body = build_image_upscale_body(
            media_id=media_id,
            target_resolution=target_resolution,
            project_id=project_id,
            recaptcha_token=token,
            at_token=shell.at,
        )
        try:
            _, response_text = await attempt.send_page(
                target_page, "SPrCad", source_path, shell, body, timeout_s=120.0
            )
        except DirectAttemptEnded as ended:
            if _flow_refused(ended.outcome):
                why = f"{', '.join(ended.outcome.reasons)}, gRPC {ended.outcome.code}"
                raise _unavailable(
                    "image", media_id, target_resolution.name, why
                ) from ended
            raise
        image_bytes, image_url = parse_image_upscale_reply(response_text)
        if image_bytes is None and image_url is not None:
            image_bytes = await fetch_signed_bytes(
                page=target_page,
                url=image_url,
                media_id=media_id,
                route="batchexecute:SPrCad",
            )

    if not image_bytes or extension_from_magic(image_bytes[:12]) not in (
        ".jpg",
        ".png",
    ):
        raise WireFormatError(
            detail="SPrCad output is not a valid PNG/JPEG",
            route="batchexecute:SPrCad",
        )
    log.info(
        "direct.image_upscale",
        media_id=media_id,
        resolution=target_resolution.name,
        bytes=len(image_bytes),
        total_ms=int((time.perf_counter() - started) * 1000),
    )
    return image_bytes


async def run_direct_video_upscale(
    *,
    tokens: RecaptchaTokenSource,
    page: Page,
    project_id: str,
    info: MediaRecordInfo,
    target: VideoUpscaleTarget,
    poll_interval_s: float,
    armed_page: Callable[[], Page] | None = None,
    on_before_submit: Callable[[], None] | None = None,
) -> bytes:
    """执行直连视频超分或导出（720p/1080p/4k/270p GIF）。"""
    started = time.perf_counter()
    target_page = armed_page() if armed_page is not None else page
    edit_path = f"/project/{project_id}/edit/{info.workflow_id or info.media_id}"

    if target.action == "gif":
        frame = await page_rpc(
            target_page, "QZasKb", [None, info.media_id], source_path=edit_path
        )
        data, gif_url = parse_gif_export_reply(frame)
        if data is None and gif_url is not None:
            data = await fetch_signed_bytes(
                page=target_page,
                url=gif_url,
                media_id=info.media_id,
                route="batchexecute:QZasKb",
            )
        if not data or not data.startswith(b"GIF8"):
            raise WireFormatError(
                detail="QZasKb output is not a valid GIF",
                route="batchexecute:QZasKb",
                charged="no",
            )
        log.info(
            "direct.video_gif",
            media_id=info.media_id,
            bytes=len(data),
            total_ms=int((time.perf_counter() - started) * 1000),
        )
        return data

    if target.action == "download_original":
        if not info.video_url:
            raise WireFormatError(
                detail=f"No signed video URL for {info.media_id}",
                route="batchexecute:as29s",
                charged="no",
            )
        data = await fetch_signed_bytes(
            page=target_page,
            url=info.video_url,
            media_id=info.media_id,
            route="flow-content.google",
        )
        verify_mp4_bytes(data, expected=info.size_bytes, media_id=info.media_id)
        check_mp4_resolution(data, target.scale)
        log.info(
            "direct.video_original",
            media_id=info.media_id,
            scale=target.scale,
            bytes=len(data),
            total_ms=int((time.perf_counter() - started) * 1000),
        )
        return data

    if target.wire_key is None or target.resolution_enum is None:
        msg = f"Upsample target {target!r} missing wire_key or resolution_enum"
        raise ValueError(msg)

    attempt = SubmitAttempt(_P0UKFB, tokens, on_before_submit=on_before_submit)
    timeout_s = _4K_POLL_TIMEOUT_S if target.scale == "4k" else _POLL_TIMEOUT_S
    eo_id = str(uuid.uuid4()).upper()
    batch_id = str(uuid.uuid4()).upper()

    async with attempt:
        token = await attempt.mint()
        shell = await page_tokens(target_page, project_id, at="direct.p0UkFb")
        body = build_video_upscale_body(
            media_id=info.media_id,
            workflow_id=info.workflow_id,
            wire_key=target.wire_key,
            aspect_slot=target.aspect_slot,
            resolution_enum=target.resolution_enum,
            project_id=project_id,
            recaptcha_token=token,
            at_token=shell.at,
            eo_id=eo_id,
            batch_id=batch_id,
        )
        try:
            _, response_text = await attempt.send_page(
                target_page, "p0UkFb", edit_path, shell, body
            )
        except DirectAttemptEnded as ended:
            if _flow_refused(ended.outcome):
                why = f"{', '.join(ended.outcome.reasons)}, gRPC {ended.outcome.code}"
                raise _unavailable("video", info.media_id, target.scale, why) from ended
            raise
        read = page_reader(target_page, f"/project/{project_id}", shell)
        submitted = extract_upscaled_record(response_text)
        if submitted is not None and submitted.is_done:
            record = submitted
        else:
            upscaled_id = (
                submitted.workflow_id if submitted else f"{info.media_id}_upsampled"
            )
            record = await poll_video(read, upscaled_id, timeout_s, poll_interval_s)
        if not record.is_done:
            raise _unavailable(
                "video", info.media_id, target.scale, record.failure_message
            )
        url, expected_size = await resolve_video_download(read, record)
        data = await fetch_signed_bytes(
            page=target_page,
            url=url,
            media_id=record.media_id or info.media_id,
            route="flow-content.google",
        )

    verify_mp4_bytes(
        data, expected=expected_size, media_id=record.media_id or info.media_id
    )
    check_mp4_resolution(data, target.scale)
    log.info(
        "direct.video_upscale",
        media_id=info.media_id,
        scale=target.scale,
        bytes=len(data),
        total_ms=int((time.perf_counter() - started) * 1000),
    )
    return data
