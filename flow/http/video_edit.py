"""直连视频上传（Scotty）、场景创建（rqZuUc）、视频续写（fZytfe）与 V2V 编辑（jIps6）。"""

import asyncio
import base64
import json
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote

from playwright.async_api import Page

from core import (
    ConfigurationError,
    FlowApiError,
    TransportTimeoutError,
    WireFormatError,
    get_logger,
    validate_image_file,
    validate_video_file,
)

from ..browser import is_flow_host, raise_if_known_landing
from ..protocol import (
    GenerationRecord,
    MediaRecordInfo,
    build_video_edit_body,
    build_video_extend_body,
)
from ..schemas import (
    EXTEND_MAX_DURATION,
    EXTEND_MIN_DURATION,
    MAX_EXTEND_REFERENCE_IMAGES,
    EditVideoRequest,
    ExtendStarted,
    ExtendStartedCallback,
    GenerationCheckpoint,
    GenerationCheckpointObserver,
    VideoResult,
    VideoStartedCallback,
    VideoStatus,
)
from ._gateway import SubmitAttempt
from ._upscale import fetch_signed_bytes
from ._video import (
    ClipSaver,
    notify_all,
    page_reader,
    parse_submitted_records,
    poll_video,
    resolve_video_download,
)
from .recover import verify_mp4_bytes
from .route import VideoEditTarget, VideoExtendTarget
from .rpc import fetch_media_record, page_rpc, page_tokens
from .submit_policy import RecaptchaTokenSource

__all__ = [
    "ExtendOutcome",
    "create_scene",
    "run_direct_video_edit",
    "run_direct_video_extend",
    "upload_video_scotty",
    "validate_edit_inputs",
    "validate_extend_inputs",
    "validate_upload_files",
    "wait_video_ingest_ready",
]

log = get_logger(__name__)

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_INPUT_HINT = "Correct the inputs and re-run; nothing was uploaded or charged."
_EXTEND_RECONCILE_HINT = (
    "Flow may have accepted this video extend before the error. "
    "Check the project in Flow before retrying."
)
_EDIT_RECONCILE_HINT = (
    "Flow may have accepted this video edit before the error. "
    "Check the project in Flow before retrying."
)
_EXTEND_SPEC = ("fZytfe", "VIDEO_GENERATION", "video extend", _EXTEND_RECONCILE_HINT)
_EDIT_SPEC = ("jIps6", "VIDEO_GENERATION", "video edit", _EDIT_RECONCILE_HINT)
_SCOTTY_CHUNK_BYTES = 8 * 1024 * 1024
_INGEST_TIMEOUT_S = 90.0
_INGEST_POLL_S = 2.0

_SCOTTY_START_JS = """async ({url, slug, totalBytes}) => {
    const xsrf = document.cookie.split(';').map(s => s.trim())
        .find(s => s.startsWith('XSRF-TOKEN='))?.split('=').slice(1).join('=');
    const headers = {
        'X-Goog-Upload-Protocol': 'resumable',
        'X-Goog-Upload-Command': 'start',
        'X-Goog-Upload-Header-Content-Length': String(totalBytes),
        'Slug': slug,
    };
    if (xsrf) {
        headers['X-Framework-Xsrf-Token'] = decodeURIComponent(xsrf);
    }
    const resp = await fetch(url, {method: 'POST', credentials: 'include', headers, body: ''});
    return {
        status: resp.status,
        uploadStatus: resp.headers.get('x-goog-upload-status') || '',
        uploadUrl: resp.headers.get('x-goog-upload-url') || '',
        granularity: resp.headers.get('x-goog-upload-chunk-granularity') || '',
        text: await resp.text(),
    };
}"""

_SCOTTY_CHUNK_JS = """async ({url, b64, offset, command, slug}) => {
    const bin = atob(b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) {
        bytes[i] = bin.charCodeAt(i);
    }
    const xsrf = document.cookie.split(';').map(s => s.trim())
        .find(s => s.startsWith('XSRF-TOKEN='))?.split('=').slice(1).join('=');
    const headers = {
        'X-Goog-Upload-Command': command,
        'X-Goog-Upload-Offset': String(offset),
        'Slug': slug,
    };
    if (xsrf) {
        headers['X-Framework-Xsrf-Token'] = decodeURIComponent(xsrf);
    }
    const resp = await fetch(url, {method: 'POST', credentials: 'include', headers, body: bytes});
    return {
        status: resp.status,
        uploadStatus: resp.headers.get('x-goog-upload-status') || '',
        text: await resp.text(),
    };
}"""


@dataclass(frozen=True, slots=True)
class ExtendOutcome:
    record: GenerationRecord
    video: bytes | None
    model_key: str | None
    aspect: str | None
    scene_id: str | None
    quoted_credits: int | None = None
    source_media_id: str | None = None
    transport: str | None = "direct_http"


async def validate_upload_files(
    source_video: Path | None, reference_images: tuple[Path, ...]
) -> None:
    """校验本地视频与参考图文件可读性及格式。"""
    try:
        if source_video is not None:
            await validate_video_file(source_video)
        for ref_path in reference_images:
            await validate_image_file(ref_path)
    except (ValueError, OSError) as exc:
        raise ConfigurationError(
            detail=f"cannot upload this file: {exc}",
            remediation_hint=(
                "Pass an existing .mp4, .m4v, .mov, .3gp or .avi video up to 1 GB, "
                "and valid image files for reference_images."
            ),
        ) from exc


async def validate_extend_inputs(
    *,
    media_id: str | None,
    source_video: Path | None,
    duration: int | None,
    reference_images: tuple[Path, ...],
    max_credits: int | None,
) -> None:
    """在创建项目或打开浏览器前校验 extend 输入参数。"""
    if bool(media_id) == bool(source_video is not None):
        raise ConfigurationError(
            detail="provide exactly one of media_id or source_video",
            remediation_hint=_INPUT_HINT,
        )
    if duration is not None and not (
        EXTEND_MIN_DURATION <= duration <= EXTEND_MAX_DURATION
    ):
        raise ConfigurationError(
            detail=(
                f"extend duration must be between {EXTEND_MIN_DURATION} and "
                f"{EXTEND_MAX_DURATION}s, got {duration}"
            ),
            remediation_hint=_INPUT_HINT,
        )
    if len(reference_images) > MAX_EXTEND_REFERENCE_IMAGES:
        raise ConfigurationError(
            detail=(
                f"video extend accepts at most {MAX_EXTEND_REFERENCE_IMAGES} reference images "
                f"(got {len(reference_images)})"
            ),
            remediation_hint=_INPUT_HINT,
        )
    if max_credits is not None and max_credits < 0:
        raise ConfigurationError(
            detail=f"max_credits must be >= 0, got {max_credits}",
            remediation_hint=_INPUT_HINT,
        )
    await validate_upload_files(source_video, reference_images)


async def validate_edit_inputs(request: EditVideoRequest) -> None:
    """校验 V2V 编辑的本地文件输入（直连模式支持 UUID 附带参考图与 360p）。"""
    await validate_upload_files(request.source_video, request.reference_images)


def _parse_scotty_upload_reply(raw: str, *, project_id: str) -> tuple[str, str]:
    try:
        data: Any = json.loads(raw.strip())
    except ValueError as exc:
        raise WireFormatError(
            detail="Scotty video upload returned non-JSON response",
            route="flow:upload/video",
            charged="no",
        ) from exc
    if not isinstance(data, dict):
        raise WireFormatError(
            detail="Scotty video upload returned unexpected JSON shape",
            route="flow:upload/video",
            charged="no",
        )
    data_dict = cast("dict[str, Any]", data)
    media_obj = data_dict.get("media")
    media_dict = (
        cast("dict[str, Any]", media_obj) if isinstance(media_obj, dict) else {}
    )
    wf_obj = data_dict.get("workflow")
    wf_dict = cast("dict[str, Any]", wf_obj) if isinstance(wf_obj, dict) else {}

    media_id = data_dict.get("mediaId") or media_dict.get("name")
    workflow_id = (
        wf_dict.get("name")
        or media_dict.get("workflowId")
        or data_dict.get("workflowId")
    )
    if (
        not isinstance(media_id, str)
        or not _UUID_RE.fullmatch(media_id)
        or not isinstance(workflow_id, str)
        or not _UUID_RE.fullmatch(workflow_id)
        or workflow_id.lower() == project_id.lower()
    ):
        raise WireFormatError(
            detail="Scotty video upload response missing mediaId or workflowId",
            route="flow:upload/video",
            charged="no",
        )
    return media_id, workflow_id


async def upload_video_scotty(
    page: Page, project_id: str, video_path: Path
) -> tuple[str, str]:
    """经页面同源 Scotty resumable 协议上传本地视频，返回 ``(media_id, workflow_id)``。"""
    project_url = f"https://flow.google.com/project/{project_id}"
    if not is_flow_host(page.url):
        await page.goto(project_url, wait_until="domcontentloaded", timeout=45_000)
        await raise_if_known_landing(
            page, requested=project_url, at="scotty_video_upload"
        )

    total_bytes = video_path.stat().st_size
    if total_bytes <= 0:
        raise ConfigurationError(
            detail=f"Video file {video_path} is empty (0 bytes).",
            remediation_hint=_INPUT_HINT,
        )

    slug = quote(video_path.name, safe="")
    start_url = f"/upload/v1/flow/upload/video/{quote(project_id, safe='')}"
    start_res = cast(
        "dict[str, Any]",
        await page.evaluate(
            _SCOTTY_START_JS,
            {"url": start_url, "slug": slug, "totalBytes": total_bytes},
        ),
    )
    status = int(start_res.get("status", 0))
    upload_url = str(start_res.get("uploadUrl", "")).strip()
    if status != 200 or not upload_url:
        raise FlowApiError(
            detail=f"Scotty video upload start failed (HTTP {status})",
            status=status or None,
            route="flow:upload/video",
            charged="no",
            remediation_hint="Check Flow authentication and try uploading again.",
        )

    gran_raw = str(start_res.get("granularity", "")).strip()
    gran = int(gran_raw) if gran_raw.isdigit() and int(gran_raw) > 0 else 1
    chunk_size = max(gran, (_SCOTTY_CHUNK_BYTES // gran) * gran)

    offset = 0
    final_text = ""
    with video_path.open("rb") as fh:
        while offset < total_bytes:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            is_last = (offset + len(chunk)) >= total_bytes
            cmd = "upload, finalize" if is_last else "upload"
            b64 = base64.b64encode(chunk).decode("ascii")
            chunk_res = cast(
                "dict[str, Any]",
                await page.evaluate(
                    _SCOTTY_CHUNK_JS,
                    {
                        "url": upload_url,
                        "b64": b64,
                        "offset": offset,
                        "command": cmd,
                        "slug": slug,
                    },
                ),
            )
            c_status = int(chunk_res.get("status", 0))
            if c_status != 200:
                raise FlowApiError(
                    detail=f"Scotty video upload chunk failed at offset {offset} (HTTP {c_status})",
                    status=c_status or None,
                    route="flow:upload/video",
                    charged="no",
                )
            offset += len(chunk)
            if is_last:
                final_text = str(chunk_res.get("text", ""))

    media_id, workflow_id = _parse_scotty_upload_reply(
        final_text, project_id=project_id
    )
    log.info(
        "direct.video_uploaded",
        media_id=media_id,
        workflow_id=workflow_id,
        bytes=total_bytes,
    )
    return media_id, workflow_id


async def wait_video_ingest_ready(
    page: Page,
    project_id: str,
    media_id: str,
    *,
    timeout_s: float = _INGEST_TIMEOUT_S,
    poll_s: float = _INGEST_POLL_S,
) -> MediaRecordInfo:
    """轮询 ``as29s`` 直至刚上传的视频完成服务端转码就绪。"""
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            info = await fetch_media_record(page, project_id, media_id)
            if (
                info.kind == "video"
                and info.status != 1
                and info.dimensions is not None
                and (info.duration_sec is not None or info.status == 3)
            ):
                return info
        except FlowApiError as exc:
            if exc.code != 5:
                raise
        if time.monotonic() >= deadline:
            raise TransportTimeoutError(
                detail=(
                    f"Uploaded video {media_id} still processing after {timeout_s:.0f}s."
                ),
                route="batchexecute:as29s",
                remediation_hint=(
                    f"Retry using source={media_id} and project={project_id}."
                ),
            )
        await asyncio.sleep(poll_s)


async def create_scene(
    page: Page,
    *,
    project_id: str,
    workflow_id: str,
    aspect_slot: int,
) -> str:
    """调用 ``rqZuUc`` 为续写创建场景，返回 ``scene_id``。"""
    frame = await page_rpc(
        page,
        "rqZuUc",
        [f"projects/{project_id}", [workflow_id], None, None, aspect_slot],
        source_path=f"/project/{project_id}",
    )
    if (
        not isinstance(frame, list)
        or not frame
        or not isinstance(frame[0], list)
        or not frame[0]
        or not isinstance(frame[0][0], str)
        or not frame[0][0]
    ):
        raise WireFormatError(
            detail="rqZuUc returned no scene_id",
            route="batchexecute:rqZuUc",
            charged="no",
        )
    return frame[0][0]


async def _submit_poll_and_fetch(
    *,
    rpcid: str,
    spec: tuple[str, str, str, str],
    tokens: RecaptchaTokenSource,
    page: Page,
    project_id: str,
    build_body: Callable[[str, str], str],
    poll_timeout_s: float,
    poll_interval_s: float,
    download: bool,
    source_media_id: str,
    armed_page: Callable[[], Page] | None,
    on_before_submit: Callable[[], None] | None,
    on_submitted: Callable[[GenerationRecord], Any] | None = None,
) -> tuple[GenerationRecord, bytes | None]:
    """公共直连提交、轮询与下载流程（供 fZytfe 与 jIps6 复用）。"""
    source_path = f"/project/{project_id}"
    attempt = SubmitAttempt(spec, tokens, on_before_submit=on_before_submit)

    async with attempt:
        target_page = armed_page() if armed_page is not None else page
        token = await attempt.mint()
        shell = await page_tokens(target_page, project_id, at=f"direct.{rpcid}")
        body = build_body(token, shell.at)
        _, response_text = await attempt.send_page(
            target_page, rpcid, source_path, shell, body
        )
        submitted = parse_submitted_records(rpcid, response_text)[0]
        if submitted.workflow_id == source_media_id:
            raise WireFormatError(
                detail=f"{rpcid} reply named source media {source_media_id} instead of new job",
                route=f"batchexecute:{rpcid}",
            )
        if on_submitted is not None:
            res = on_submitted(submitted)
            if asyncio.iscoroutine(res):
                await res
        read = page_reader(target_page, source_path, shell)
        record = await poll_video(
            read, submitted.workflow_id, poll_timeout_s, poll_interval_s
        )
        video_bytes: bytes | None = None
        if download and record.is_done:
            url, expected_size = await resolve_video_download(read, record)
            video_bytes = await fetch_signed_bytes(
                page=target_page,
                url=url,
                media_id=record.media_id or submitted.media_id,
                route="flow-content.google",
            )
            verify_mp4_bytes(
                video_bytes, expected=expected_size, media_id=record.media_id
            )
        return record, video_bytes


async def run_direct_video_extend(  # noqa: PLR0913
    *,
    tokens: RecaptchaTokenSource,
    page: Page,
    project_id: str,
    info: MediaRecordInfo,
    target: VideoExtendTarget,
    prompt: str,
    references: tuple[tuple[str, str], ...],
    poll_timeout_s: float,
    poll_interval_s: float,
    quoted_credits: int | None = None,
    armed_page: Callable[[], Page] | None = None,
    on_before_submit: Callable[[], None] | None = None,
    on_started: ExtendStartedCallback | None = None,
    on_checkpoint: GenerationCheckpointObserver | None = None,
) -> ExtendOutcome:
    """执行直连视频续写（rqZuUc + fZytfe + jwpduf + as29s）。"""
    started_ts = time.perf_counter()
    target_page = armed_page() if armed_page is not None else page
    scene_id = await create_scene(
        target_page,
        project_id=project_id,
        workflow_id=info.workflow_id or info.media_id,
        aspect_slot=target.aspect_slot,
    )
    aspect_label = "9:16" if target.aspect_slot == 1 else "16:9"
    eo_id = str(uuid.uuid4()).upper()
    gr_id = str(uuid.uuid4()).upper()
    batch_id = str(uuid.uuid4()).upper()

    def handle_started(sub: GenerationRecord) -> None:
        if on_checkpoint is not None:
            on_checkpoint(
                GenerationCheckpoint(
                    phase="remote_started",
                    operation_id=sub.media_id,
                    media_ids=(sub.media_id,),
                    workflow_ids=(sub.workflow_id,) if sub.workflow_id else (),
                )
            )
        if on_started is not None:
            on_started(
                ExtendStarted(
                    media_id=sub.media_id,
                    workflow_id=sub.workflow_id,
                    model_key=target.wire_key,
                    unit_cost=quoted_credits,
                ),
                aspect_label,
            )

    record, video_bytes = await _submit_poll_and_fetch(
        rpcid="fZytfe",
        spec=_EXTEND_SPEC,
        tokens=tokens,
        page=page,
        project_id=project_id,
        build_body=lambda tok, at: build_video_extend_body(
            source_media_id=info.media_id,
            prompt=prompt,
            wire_key=target.wire_key,
            aspect_slot=target.aspect_slot,
            project_id=project_id,
            recaptcha_token=tok,
            at_token=at,
            eo_id=eo_id,
            gr_id=gr_id,
            batch_id=batch_id,
            scene_id=scene_id,
            references=references,
            resolution_enum=target.resolution_enum,
        ),
        poll_timeout_s=poll_timeout_s,
        poll_interval_s=poll_interval_s,
        download=True,
        source_media_id=info.media_id,
        armed_page=armed_page,
        on_before_submit=on_before_submit,
        on_submitted=handle_started,
    )
    log.info(
        "direct.video_extend",
        source=info.media_id,
        scene_id=scene_id,
        wire_key=target.wire_key,
        total_ms=int((time.perf_counter() - started_ts) * 1000),
    )
    return ExtendOutcome(
        record=record,
        video=video_bytes,
        model_key=target.wire_key,
        aspect=aspect_label,
        scene_id=scene_id,
        quoted_credits=quoted_credits,
        source_media_id=info.media_id,
        transport="direct_http",
    )


async def run_direct_video_edit(  # noqa: PLR0913
    *,
    tokens: RecaptchaTokenSource,
    page: Page,
    project_id: str,
    request: EditVideoRequest,
    info: MediaRecordInfo,
    target: VideoEditTarget,
    references: tuple[tuple[str, str], ...],
    save: ClipSaver,
    download: bool,
    poll_timeout_s: float,
    poll_interval_s: float,
    quoted_credits: int | None = None,
    armed_page: Callable[[], Page] | None = None,
    on_before_submit: Callable[[], None] | None = None,
    on_started: VideoStartedCallback | None = None,
) -> VideoResult:
    """执行直连视频 V2V 编辑（jIps6 + jwpduf + as29s）。"""
    started_ts = time.perf_counter()
    eo_id = str(uuid.uuid4()).upper()
    gr_id = str(uuid.uuid4()).upper()
    batch_id = str(uuid.uuid4()).upper()

    record, video_bytes = await _submit_poll_and_fetch(
        rpcid="jIps6",
        spec=_EDIT_SPEC,
        tokens=tokens,
        page=page,
        project_id=project_id,
        build_body=lambda tok, at: build_video_edit_body(
            source_media_id=info.media_id,
            prompt=request.prompt,
            wire_key=target.wire_key,
            aspect_slot=target.aspect_slot,
            project_id=project_id,
            recaptcha_token=tok,
            at_token=at,
            eo_id=eo_id,
            gr_id=gr_id,
            batch_id=batch_id,
            source_duration_sec=info.duration_sec or info.duration_s,
            max_duration_s=target.max_duration_s,
            references=references,
            resolution_enum=target.resolution_enum,
        ),
        poll_timeout_s=poll_timeout_s,
        poll_interval_s=poll_interval_s,
        download=download,
        source_media_id=info.media_id,
        armed_page=armed_page,
        on_before_submit=on_before_submit,
        on_submitted=lambda sub: notify_all(on_started, [sub], project_id),
    )

    local_path: Path | None = None
    if download and record.is_done and video_bytes is not None:
        local_path = await save(record.media_id, video_bytes)

    log.info(
        "direct.video_edit",
        source=info.media_id,
        wire_key=target.wire_key,
        total_ms=int((time.perf_counter() - started_ts) * 1000),
    )
    return VideoResult(
        status=VideoStatus(
            media_id=record.media_id,
            status=(
                "MEDIA_GENERATION_STATUS_SUCCESSFUL"
                if record.is_done
                else "MEDIA_GENERATION_STATUS_FAILED"
            ),
            error_message=None if record.is_done else record.failure_message,
        ),
        local_path=local_path,
        local_paths=(local_path,) if local_path else (),
        media_ids=(record.media_id,),
        workflow_ids=(record.workflow_id,),
        project_id=project_id,
        flow_operation_id=record.workflow_id,
        workflow_id=record.workflow_id,
        quoted_credits=quoted_credits,
        transport="direct_http",
    )
