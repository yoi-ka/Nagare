"""Generation record parsers for exact or derived record IDs (e.g. ``<uuid>_upsampled``)."""

import base64
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, Literal, cast
from urllib.parse import urlsplit

from core import (
    CONTENT_SAFETY_REASONS,
    ContentPolicyError,
    WafRejectionError,
    WireFormatError,
    get_logger,
)

from ..schemas import GeneratedImage, GenerateImageRequest
from ._json import as_list, at, full_size_media_url, https_url
from .batchexecute import (
    UNUSUAL_ACTIVITY_REASON,
    GenerationRecord,
    clip_url,
    flow_error,
    image_records,
    parse_frames,
    rpc_errors,
)

log = get_logger(__name__)

_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I
)
_IMAGE_SUBMIT_RPC = "ogiZ0b"
_UPLOAD_RPC = "maseQ"

# 未就绪占位状态码
_STUB_STATUS = 4
_VIDEO_RES_BY_CODE: dict[int, str] = {4: "360p", 1: "720p", 2: "1080p", 3: "4k"}


@dataclass(frozen=True)
class MediaRecordInfo:
    """从 ``as29s`` 解析出的媒体元数据。"""

    media_id: str
    project_id: str
    workflow_id: str
    kind: Literal["image", "video", "unknown"]
    video_url: str | None = None
    image_url: str | None = None
    size_bytes: int | None = None
    aspect_slot: int = 2
    duration_s: int | None = None
    dimensions: tuple[int, int] | None = None
    resolution: str | None = None
    status: int | None = None
    duration_sec: float | None = None


def find_exact_record(node: object, record_id: str) -> list[Any] | None:
    """The first list, depth-first, whose slot 0 is ``record_id`` and slot 5 a list."""
    items = as_list(node)
    if items is None:
        return None
    if len(items) > 5 and items[0] == record_id and isinstance(items[5], list):
        return items
    for child in items:
        found = find_exact_record(child, record_id)
        if found is not None:
            return found
    return None


def _exact_records(text: str, rpcid: str, record_id: str) -> Iterator[list[Any]]:
    for frame_rpcid, payload in parse_frames(text):
        rec = find_exact_record(payload, record_id) if frame_rpcid == rpcid else None
        if rec is not None:
            yield rec


def existing_record(text: str, rpcid: str, record_id: str) -> GenerationRecord | None:
    """The record for ``record_id`` in ``rpcid``'s frames, or ``None`` when absent or a stub."""
    for rec in _exact_records(text, rpcid, record_id):
        if isinstance(rec[2], str) and rec[2]:
            return _decode(rec)
    return None


def failed_record(text: str, rpcid: str, record_id: str) -> GenerationRecord | None:
    """Return failed record for ``record_id``, ignoring status-4 stubs without errors."""
    for rec in _exact_records(text, rpcid, record_id):
        record = _decode(rec)
        if record.is_failed and (
            record.error_code is not None or record.status != _STUB_STATUS
        ):
            return record
    return None


def original_video_url(text: str, record_id: str) -> str | None:
    """Extract ``/video/<record_id>`` HTTPS URL from an ``as29s`` reply."""
    for frame_rpcid, payload in parse_frames(text):
        if frame_rpcid != "as29s":
            continue
        rec = find_exact_record(payload, record_id)
        for value in _strings(rec):
            parts = urlsplit(value)
            if parts.scheme == "https" and parts.path == f"/video/{record_id}":
                return value
        if rec is not None:
            info = parse_media_record(rec)
            if info.video_url:
                return info.video_url
    return None


def _resolution_from_dims(dims: tuple[int, int]) -> str:
    short_side = min(dims)
    if short_side <= 400:
        return "360p"
    if short_side <= 800:
        return "720p"
    if short_side <= 1200:
        return "1080p"
    return "4k"


def parse_media_record(payload: object) -> MediaRecordInfo:
    """解析 ``as29s`` 响应帧为 :class:`MediaRecordInfo`。"""
    rec = as_list(payload)
    if rec is None or len(rec) < 6 or not isinstance(rec[0], str) or not rec[0]:
        raise WireFormatError(
            detail="Unexpected as29s media record shape",
            route="batchexecute:as29s",
            charged="no",
        )
    media_id = rec[0]
    project_id = rec[1] if isinstance(rec[1], str) else ""
    workflow_id = rec[2] if isinstance(rec[2], str) else ""
    size_raw = at(rec, 5, 13)
    size_bytes = size_raw if isinstance(size_raw, int) else None
    status_cell = as_list(at(rec, 5, 8))
    status = (
        status_cell[0]
        if status_cell
        and isinstance(status_cell[0], int)
        and not isinstance(status_cell[0], bool)
        else None
    )

    if len(rec) > 7 and isinstance(rec[7], list):
        video_url = clip_url(at(rec, 7, 0, 8)) or clip_url(at(rec, 7, 5, 1, 0))
        dims: tuple[int, int] | None = None
        dims_raw = as_list(at(rec, 7, 1))
        if (
            dims_raw
            and len(dims_raw) >= 2
            and isinstance(dims_raw[0], int)
            and isinstance(dims_raw[1], int)
            and dims_raw[0] > 0
            and dims_raw[1] > 0
        ):
            dims = (dims_raw[0], dims_raw[1])
        raw_aspect = at(rec, 7, 0, 16)
        if raw_aspect in (1, 2):
            aspect_slot = raw_aspect
        elif dims is not None:
            aspect_slot = 1 if dims[1] > dims[0] else 2
        else:
            aspect_slot = 2
        duration_sec: float | None = None
        duration_s: int | None = None
        dur_tuple = as_list(at(rec, 7, 1, 2))
        if dur_tuple:
            raw_sec = dur_tuple[0]
            raw_nanos = dur_tuple[1] if len(dur_tuple) > 1 else 0
            sec = (
                raw_sec
                if isinstance(raw_sec, int)
                and not isinstance(raw_sec, bool)
                and raw_sec >= 0
                else 0
            )
            nanos = (
                raw_nanos
                if isinstance(raw_nanos, int)
                and not isinstance(raw_nanos, bool)
                and raw_nanos >= 0
                else 0
            )
            total_sec = sec + nanos / 1_000_000_000
            if total_sec > 0:
                duration_sec = total_sec
                duration_s = sec if sec > 0 else 1
        if dims is not None:
            resolution = _resolution_from_dims(dims)
        else:
            code = at(rec, 5, 6, 1, 0, 5)
            if not isinstance(code, int):
                code = at(rec, 7, 0, 17, 1, 0, 5)
            resolution = (
                _VIDEO_RES_BY_CODE.get(code, "720p")
                if isinstance(code, int)
                else "720p"
            )
        return MediaRecordInfo(
            media_id=media_id,
            project_id=project_id,
            workflow_id=workflow_id,
            kind="video",
            video_url=video_url,
            size_bytes=size_bytes,
            aspect_slot=aspect_slot,
            duration_s=duration_s,
            dimensions=dims,
            resolution=resolution,
            status=status,
            duration_sec=duration_sec,
        )

    if len(rec) > 6 and isinstance(rec[6], list):
        raw_image_url = (
            https_url(at(rec, 6, 0, 13))
            or https_url(at(rec, 6, 5, 1))
            or https_url(at(rec, 6, 1, 3))
        )
        image_url = full_size_media_url(raw_image_url) if raw_image_url else None
        dims = None
        dims_raw = as_list(at(rec, 6, 2))
        if (
            dims_raw
            and len(dims_raw) >= 2
            and isinstance(dims_raw[0], int)
            and isinstance(dims_raw[1], int)
            and dims_raw[0] > 0
            and dims_raw[1] > 0
        ):
            dims = (dims_raw[0], dims_raw[1])
        return MediaRecordInfo(
            media_id=media_id,
            project_id=project_id,
            workflow_id=workflow_id,
            kind="image",
            image_url=image_url,
            size_bytes=size_bytes,
            dimensions=dims,
            status=status,
        )

    return MediaRecordInfo(
        media_id=media_id,
        project_id=project_id,
        workflow_id=workflow_id,
        kind="unknown",
        size_bytes=size_bytes,
        status=status,
    )


def find_media_id_by_workflow(
    payload: object, *, project_id: str, workflow_id: str
) -> str | None:
    """在 ``Zzl0ze`` 项目响应中按 ``workflow_id`` 反查主记录 ``media_id``。"""
    candidates: list[str] = []

    def _walk(node: object) -> None:
        items = as_list(node)
        if items is None:
            return
        if (
            len(items) >= 7
            and isinstance(items[0], str)
            and items[0]
            and items[1] == project_id
            and items[2] == workflow_id
        ):
            candidates.append(items[0])
            return
        for child in items:
            _walk(child)

    _walk(payload)
    if not candidates:
        return None
    for mid in candidates:
        if "_upsampled" not in mid:
            return mid
    return candidates[0]


def parse_image_upscale_reply(text: str) -> tuple[bytes | None, str | None]:
    """解析 ``SPrCad`` 响应，返回 ``(image_bytes, image_url)``。"""
    for err in rpc_errors(text):
        if err.rpcid == "SPrCad":
            raise WireFormatError(
                detail=f"SPrCad RPC refused: code={err.code} reasons={err.reasons}",
                route="batchexecute:SPrCad",
            )
    for rpcid, payload in parse_frames(text):
        if rpcid != "SPrCad":
            continue
        items = as_list(payload)
        if not items:
            continue
        if len(items) >= 2 and isinstance(items[1], str) and items[1]:
            try:
                return base64.b64decode(items[1], validate=True), None
            except ValueError as exc:
                raise WireFormatError(
                    detail="SPrCad returned undecodable base64 image data",
                    route="batchexecute:SPrCad",
                ) from exc
        raw_image_url = https_url(at(items, 0, 6, 0, 13)) or https_url(
            at(items, 0, 6, 5, 1)
        )
        if raw_image_url:
            return None, full_size_media_url(raw_image_url)
    raise WireFormatError(
        detail="SPrCad returned neither image bytes nor image URL",
        route="batchexecute:SPrCad",
    )


def parse_gif_export_reply(frame: object) -> tuple[bytes | None, str | None]:
    """解析 ``QZasKb`` 响应，返回 ``(gif_bytes, gif_url)``。"""
    row = as_list(frame)
    if row:
        if len(row) >= 2 and isinstance(row[1], str) and row[1].startswith("https://"):
            return None, row[1]
        if len(row) >= 1 and isinstance(row[0], str) and row[0]:
            try:
                return base64.b64decode(row[0], validate=True), None
            except ValueError as exc:
                raise WireFormatError(
                    detail="QZasKb returned undecodable base64 GIF data",
                    route="batchexecute:QZasKb",
                    charged="no",
                ) from exc
    raise WireFormatError(
        detail="QZasKb returned neither GIF URL nor base64 data",
        route="batchexecute:QZasKb",
        charged="no",
    )


def extract_upscaled_record(text: str) -> GenerationRecord | None:
    """从 ``p0UkFb`` 响应提取提交后的超分记录（支持带 ``_upsampled`` 后缀的 ID）。"""

    def _find(node: object) -> list[Any] | None:
        items = as_list(node)
        if items is None:
            return None
        if (
            len(items) > 5
            and isinstance(items[0], str)
            and items[0]
            and isinstance(items[1], str)
            and items[1]
            and isinstance(items[5], list)
        ):
            return items
        for child in items:
            found = _find(child)
            if found is not None:
                return found
        return None

    for rpcid, payload in parse_frames(text):
        if rpcid != "p0UkFb":
            continue
        rec = _find(payload)
        if rec is not None:
            return _decode(rec)
    return None


def _strings(node: object) -> list[str]:
    if isinstance(node, str):
        return [node]
    items = as_list(node)
    return [s for item in items for s in _strings(item)] if items is not None else []


def _decode(rec: list[Any]) -> GenerationRecord:
    status_cell = as_list(at(rec, 5, 8))
    status: object = status_cell[0] if status_cell else None
    size: object = at(rec, 5, 13)
    error_code, error_message = flow_error(status_cell)
    return GenerationRecord(
        workflow_id=cast("str", rec[0]),
        project_id=rec[1] if isinstance(rec[1], str) else "",
        media_id=rec[2] if isinstance(rec[2], str) else "",
        status=status if isinstance(status, int) else None,
        size_bytes=size if isinstance(size, int) else None,
        error_code=error_code,
        error_message=error_message,
    )


def extract_submit_refusal(
    text: str, rpcids: tuple[str, ...]
) -> WafRejectionError | ContentPolicyError | None:
    """Return WafRejectionError or ContentPolicyError if submit reply carries a refusal reason."""
    for err in rpc_errors(text):
        if err.rpcid not in rpcids:
            continue
        route = f"batchexecute:{err.rpcid}"
        if err.reasons:
            log.info(
                "direct.submit_refused",
                rpc=err.rpcid,
                code=err.code,
                reasons=err.reasons,
            )
        if UNUSUAL_ACTIVITY_REASON in err.reasons:
            return WafRejectionError(
                detail=f"Flow refused the submit: {UNUSUAL_ACTIVITY_REASON} (gRPC {err.code})",
                route=route,
                remediation_hint=(
                    "Flow's bot check scored this browser profile as unusual activity; "
                    "the prompt is not the cause and nothing was charged. Wait a few "
                    "hours before retrying on this profile, or use another profile."
                ),
            )
        safety = next((r for r in err.reasons if r in CONTENT_SAFETY_REASONS), None)
        if safety is not None:
            return ContentPolicyError(
                detail=f"Flow refused the submit: {safety} (gRPC {err.code})",
                route=route,
            )
    return None


def extract_upload_media_id(text: str) -> str | None:
    """Extract the first UUID from ``maseQ`` frames in a batchexecute reply."""
    for rid, payload in parse_frames(text):
        if rid != _UPLOAD_RPC:
            continue
        m = _UUID_RE.search(str(payload))
        if m:
            return m.group(0)
    return None


def parse_image_generation_reply(
    text: str, request: GenerateImageRequest
) -> list[GeneratedImage]:
    """Extract GeneratedImage DTOs from an ``ogiZ0b`` batchexecute response."""
    refusal = extract_submit_refusal(text, (_IMAGE_SUBMIT_RPC,))
    if refusal is not None:
        raise refusal
    parsed = parse_frames(text)
    records = [
        record
        for rpcid, payload in parsed
        if rpcid == _IMAGE_SUBMIT_RPC
        for record in image_records(rpcid, payload)
    ]
    if not records:
        log.warning(
            "direct.image_submit_unparsed_reply",
            rpcid=_IMAGE_SUBMIT_RPC,
            text_len=len(text),
            parsed_count=len(parsed),
            parsed_rpcids=[p[0] for p in parsed],
        )
        raise WireFormatError(
            detail="image submit returned no ogiZ0b frame",
            route=f"batchexecute:{_IMAGE_SUBMIT_RPC}",
        )
    return [
        GeneratedImage(
            media_name=record.media_id,
            workflow_id=record.workflow_id,
            seed=record.seed,
            prompt=record.prompt,
            model_name_type=None,
            aspect_ratio=request.aspect.value,
            fife_url=record.image_url,
            dimensions=record.dimensions,
            display_name=record.display_name,
        )
        for record in records
    ]
