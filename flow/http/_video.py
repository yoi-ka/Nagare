"""直连视频生成（YhhmEf / eb1hJf / nprQif / MZZa6b）。"""

import asyncio
import inspect
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import Page

from auth import context_http_get
from core import (
    MediaDownloadError,
    TransportTimeoutError,
    WireFormatError,
    get_logger,
)

from ..browser import (
    is_allowed_download_host,
    recoverable_clip_hint,
)
from ..protocol import (
    GenerationRecord,
    Tokens,
    build_image_to_video_body,
    build_interpolation_video_body,
    build_reference_video_body,
    build_text_to_video_body,
    existing_record,
    failed_record,
    generation_records,
    original_video_url,
    parse_frames,
)
from ..schemas import (
    GenerateVideoRequest,
    VideoResult,
    VideoStarted,
    VideoStartedCallback,
    VideoStatus,
)
from ._gateway import SubmitAttempt
from .recover import verify_mp4_bytes
from .route import VideoWireTarget
from .rpc import page_rpc_raw, page_tokens
from .submit_policy import RecaptchaTokenSource

log = get_logger(__name__)
ClipSaver = Callable[[str, bytes], Awaitable[Path]]

_RECONCILE_HINT = (
    "Flow may have accepted this video request before the error, so Nagare did not resend "
    "it. Check the project in Flow for the new clip before running the command again."
)
_SPECS: dict[str, tuple[str, str, str, str]] = {
    rpcid: (rpcid, "VIDEO_GENERATION", "video submit", _RECONCILE_HINT)
    for rpcid in ("YhhmEf", "eb1hJf", "nprQif", "MZZa6b")
}

StartFrame = tuple[str, list[float | int | None] | None]  # (media_id, crop_box)


@dataclass(frozen=True)
class VideoJob:
    request: GenerateVideoRequest
    target: VideoWireTarget
    save: ClipSaver
    download: bool
    poll_timeout_s: float
    poll_interval_s: float
    start: StartFrame | None = None
    end: StartFrame | None = None
    references: tuple[tuple[str, str], ...] = ()
    characters: tuple[tuple[str, str], ...] = ()
    audios: tuple[tuple[str, str], ...] = ()
    quoted_credits: int | None = None
    on_started: VideoStartedCallback | None = None


async def run_direct_video(
    *,
    tokens: RecaptchaTokenSource,
    page: Page,
    project_id: str,
    job: VideoJob,
    armed_page: Callable[[], Page] | None = None,
    on_before_submit: Callable[[], None] | None = None,
) -> VideoResult:
    """执行直连视频生成：签发、提交、批量轮询并按需下载全部成片。"""
    request, target = job.request, job.target
    started = time.perf_counter()
    spec = _SPECS[target.rpcid]
    source = f"/project/{project_id}"
    attempt = SubmitAttempt(spec, tokens, on_before_submit=on_before_submit)

    async with attempt:
        token = await attempt.mint()
        target_page = armed_page() if armed_page is not None else page
        shell = await page_tokens(target_page, project_id, at=f"direct.{target.rpcid}")
        body = _submit_body(job, project_id, token, shell.at)
        log.info(
            "direct.frame_built",
            rpcid=target.rpcid,
            wire_key=target.wire_key,
            count=request.count,
        )
        status, response_text = await attempt.send_page(
            target_page, target.rpcid, source, shell, body
        )
        submitted = parse_submitted_records(target.rpcid, response_text)
        log.info(
            "direct.video_post",
            status=status,
            workflow_ids=[r.workflow_id for r in submitted],
        )
        await notify_all(job.on_started, submitted, project_id)
        read = page_reader(target_page, source, shell)
        records = await _poll_all(
            read,
            [r.workflow_id for r in submitted],
            job.poll_timeout_s,
            job.poll_interval_s,
        )
        local_paths: list[Path] = []
        if job.download:
            for record in records:
                if record.is_done:
                    local_paths.append(
                        await _download_page(target_page, read, record, job.save)
                    )

    log.info("direct.video", total_ms=int((time.perf_counter() - started) * 1000))
    done_records = [r for r in records if r.is_done]
    primary = done_records[0] if done_records else records[0]
    all_succeeded = len(done_records) == len(records)
    failure_msg = next((r.failure_message for r in records if not r.is_done), None)
    return VideoResult(
        status=VideoStatus(
            media_id=primary.media_id,
            status=(
                "MEDIA_GENERATION_STATUS_SUCCESSFUL"
                if all_succeeded
                else "MEDIA_GENERATION_STATUS_FAILED"
            ),
            error_message=None if all_succeeded else failure_msg,
        ),
        local_path=local_paths[0] if local_paths else None,
        local_paths=tuple(local_paths),
        media_ids=tuple(r.media_id for r in records),
        workflow_ids=tuple(r.workflow_id for r in records),
        project_id=project_id,
        flow_operation_id=primary.workflow_id,
        workflow_id=primary.workflow_id,
        quoted_credits=job.quoted_credits,
        transport="direct_http",
        sent_request=request,
    )


def _submit_body(job: VideoJob, project_id: str, token: str, at: str) -> str:
    request, target = job.request, job.target
    id_pairs = tuple(
        (str(uuid.uuid4()).upper(), str(uuid.uuid4()).upper())
        for _ in range(request.count)
    )
    batch_id = str(uuid.uuid4()).upper()
    common: dict[str, object] = {
        "prompt": request.prompt,
        "wire_key": target.wire_key,
        "aspect_slot": target.aspect_slot,
        "project_id": project_id,
        "recaptcha_token": token,
        "at_token": at,
        "request_id_pairs": id_pairs,
        "batch_id": batch_id,
        "resolution_enum": target.resolution_enum,
    }
    if target.rpcid == "YhhmEf":
        return build_text_to_video_body(**common)  # type: ignore[arg-type]
    if target.rpcid == "eb1hJf":
        if job.start is None:
            raise ValueError("eb1hJf requires start frame")
        return build_image_to_video_body(
            start_media_id=job.start[0],
            crop=job.start[1],
            **common,  # type: ignore[arg-type]
        )
    if target.rpcid == "nprQif":
        if job.start is None or job.end is None:
            raise ValueError("nprQif requires both start and end frames")
        return build_interpolation_video_body(
            start_media_id=job.start[0],
            start_crop=job.start[1],
            end_media_id=job.end[0],
            end_crop=job.end[1],
            **common,  # type: ignore[arg-type]
        )
    if target.rpcid == "MZZa6b":
        return build_reference_video_body(
            references=job.references,
            characters=job.characters,
            audios=job.audios,
            **common,  # type: ignore[arg-type]
        )
    msg = f"Unsupported video RPC {target.rpcid!r}"
    raise ValueError(msg)


def page_reader(
    page: Page, source: str, shell: Tokens
) -> Callable[[str, object], Awaitable[str]]:
    async def read(rpcid: str, payload: object) -> str:
        payload_list = payload if isinstance(payload, list) else None
        return await page_rpc_raw(
            page,
            rpcid,
            payload=payload_list,
            source_path=source,
            tokens=shell,
            billed=True,
        )

    return read


def parse_submitted_records(rpcid: str, text: str) -> list[GenerationRecord]:
    payloads = [payload for frame, payload in parse_frames(text) if frame == rpcid]
    return generation_records(rpcid, payloads[0] if payloads else None)


async def notify_all(
    on_started: VideoStartedCallback | None,
    records: list[GenerationRecord],
    project_id: str,
) -> None:
    if on_started is None:
        return
    for record in records:
        started = VideoStarted(
            media_id=record.media_id,
            project_id=project_id,
            flow_operation_id=record.workflow_id,
            workflow_id=record.workflow_id,
        )
        pending = on_started(started)
        if inspect.isawaitable(pending):
            await pending


async def poll_video(
    read: Callable[[str, object], Awaitable[str]],
    workflow_id: str,
    timeout_s: float,
    interval_s: float,
) -> GenerationRecord:
    """轮询单个 workflow 直至终态。"""
    return (await _poll_all(read, [workflow_id], timeout_s, interval_s))[0]


async def _poll_all(
    read: Callable[[str, object], Awaitable[str]],
    workflow_ids: list[str],
    timeout_s: float,
    interval_s: float,
) -> list[GenerationRecord]:
    """批量轮询 jwpduf 直至全部任务终态。"""
    deadline = time.monotonic() + timeout_s
    polls = 0
    settled: dict[str, GenerationRecord] = {}
    while True:
        pending = [wf for wf in workflow_ids if wf not in settled]
        if not pending:
            log.info("direct.video_poll", polls=polls, count=len(workflow_ids))
            return [settled[wf] for wf in workflow_ids]
        text = await read("jwpduf", [None, None, [[wf] for wf in pending]])
        polls += 1
        for wf in pending:
            record = existing_record(text, "jwpduf", wf) or failed_record(
                text, "jwpduf", wf
            )
            if record is not None and (record.is_done or record.is_failed):
                settled[wf] = record
        if len(settled) == len(workflow_ids):
            log.info("direct.video_poll", polls=polls, count=len(workflow_ids))
            return [settled[wf] for wf in workflow_ids]
        if time.monotonic() >= deadline:
            missing = [wf for wf in workflow_ids if wf not in settled]
            raise TransportTimeoutError(
                detail=(
                    f"direct video {missing[0]} not finished after {timeout_s:.0f} s of jwpduf"
                ),
                route="batchexecute:jwpduf",
                next_action="reconcile",
                remediation_hint=_RECONCILE_HINT,
            )
        await asyncio.sleep(interval_s)


async def resolve_video_download(
    read: Callable[[str, object], Awaitable[str]],
    record: GenerationRecord,
) -> tuple[str, int | None]:
    media_id, workflow_id = record.media_id, record.workflow_id
    text = await read("as29s", [workflow_id])
    url = original_video_url(text, workflow_id)
    if url is None:
        raise WireFormatError(
            detail=f"as29s named no original mp4 for workflow {workflow_id}",
            route="batchexecute:as29s",
            remediation_hint=recoverable_clip_hint(media_id),
        )
    if not is_allowed_download_host(url):
        raise WireFormatError(
            detail=(
                f"video download: refusing {urlsplit(url).hostname!r} (not an allowed Google host)"
            ),
            route="batchexecute:as29s",
            remediation_hint=recoverable_clip_hint(media_id),
        )
    expected = existing_record(text, "as29s", workflow_id)
    size = expected.size_bytes if expected is not None and expected.size_bytes else None
    return url, size or record.size_bytes


async def _download_page(
    page: Page,
    read: Callable[[str, object], Awaitable[str]],
    record: GenerationRecord,
    save: ClipSaver,
) -> Path:
    url, expected_size = await resolve_video_download(read, record)
    resp = await context_http_get(
        page.context, url, max_redirects=2, max_retries=2, timeout_s=120.0
    )
    if resp.status != 200:
        raise MediaDownloadError(
            media_id=record.media_id,
            detail=f"video download answered HTTP {resp.status} for {record.media_id!r}",
            status=resp.status,
            route="flow-content.google",
            remediation_hint=recoverable_clip_hint(record.media_id),
            retryable=False,
        )
    body = await resp.body()
    verify_mp4_bytes(body, expected=expected_size, media_id=record.media_id)
    return await save(record.media_id, body)
