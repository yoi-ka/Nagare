"""Google ``batchexecute`` envelope parser and Flow generation record decoder."""

import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from core import WireFormatError, scrub_secrets

from ._json import as_list, at, full_size_media_url, https_url

_XSSI_PREFIX = ")]}'"
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")
_TOKEN_RE = re.compile(r"[A-Za-z0-9_\-]{120,}")
_HEAD_DELIMITERS = " \"',[]"
_HEAD_SCRUB_CHARS = 4096

STATUS_RUNNING = 2
STATUS_DONE = 3
STATUS_SUBMITTED = 6

UNUSUAL_ACTIVITY_REASON = "PUBLIC_ERROR_UNUSUAL_ACTIVITY"


@dataclass(frozen=True)
class GenerationRecord:
    """One generation record reported by Flow."""

    workflow_id: str
    project_id: str
    media_id: str
    status: int | None
    video_url: str | None = None
    poster_url: str | None = None
    size_bytes: int | None = None
    error_code: int | None = None
    error_message: str | None = None

    @property
    def is_done(self) -> bool:
        return self.status == STATUS_DONE

    @property
    def is_running(self) -> bool:
        return self.status in (STATUS_RUNNING, STATUS_SUBMITTED)

    @property
    def is_failed(self) -> bool:
        return self.status is not None and not self.is_done and not self.is_running

    @property
    def failure_message(self) -> str:
        if self.error_code is not None and self.error_message:
            return f"Flow failed the generation (code {self.error_code}): {self.error_message}"
        return f"Flow reported status {self.status}"


@dataclass(frozen=True)
class ImageGenerationRecord:
    """Completed image record from ``ogiZ0b`` reply."""

    media_id: str
    workflow_id: str
    project_id: str
    seed: int
    prompt: str
    image_url: str
    dimensions: tuple[int, int]
    display_name: str | None = None


def _wrb_rows(text: str) -> list[list[Any]]:
    """Extract undecoded ``["wrb.fr", "<rpcid>", …]`` rows; returns [] for non-envelope bodies."""
    if not text:
        return []
    body = text.lstrip()
    if body.startswith(_XSSI_PREFIX):
        body = body[len(_XSSI_PREFIX) :]
    decoder = json.JSONDecoder()
    rows: list[list[Any]] = []
    for raw in body.splitlines():
        line = raw.strip()
        if not line.startswith("["):
            continue
        try:
            decoded, _ = decoder.raw_decode(line)
        except ValueError:
            continue
        for raw_item in as_list(decoded) or []:
            item = as_list(raw_item)
            if (
                item is not None
                and len(item) >= 3
                and item[0] == "wrb.fr"
                and isinstance(item[1], str)
            ):
                rows.append(item)
    return rows


def parse_frames(text: str) -> list[tuple[str, Any]]:
    """Decode non-null ``wrb.fr`` frames as ``(rpcid, payload)``."""
    frames: list[tuple[str, Any]] = []
    for item in _wrb_rows(text):
        if not isinstance(item[2], str):
            continue
        try:
            payload: Any = json.loads(item[2])
        except ValueError:
            payload = None
        frames.append((item[1], payload))
    return frames


@dataclass(frozen=True)
class RpcError:
    """Failed ``wrb.fr`` frame with null payload and gRPC status/reasons from slot 5."""

    rpcid: str
    code: int | None
    reasons: tuple[str, ...]


def _strings(node: object) -> list[str]:
    if isinstance(node, str):
        return [node]
    return [s for child in as_list(node) or [] for s in _strings(child)]


def rpc_errors(text: str) -> list[RpcError]:
    """Extract error envelopes skipped by :func:`parse_frames`."""
    errors: list[RpcError] = []
    for item in _wrb_rows(text):
        status = as_list(item[5]) if item[2] is None and len(item) > 5 else None
        if not status:
            continue
        code = status[0] if isinstance(status[0], int) else None
        details = status[2] if len(status) > 2 else None
        reasons = tuple(
            s for s in _strings(details) if not s.startswith("type.googleapis.com/")
        )
        errors.append(RpcError(item[1], code, reasons))
    return errors


def _is_record(node: list[Any]) -> bool:
    # 槽位 3 可能为 null，仅校验前 3 个 UUID 与槽位 5 的 DETAILS 列表
    if len(node) < 6 or not isinstance(node[5], list):
        return False
    return all(isinstance(node[i], str) and _UUID_RE.match(node[i]) for i in (0, 1, 2))


def find_record(node: object, want: tuple[int, str] | None = None) -> list[Any] | None:
    """Find first record-shaped list depth-first, optionally matching ``want=(slot, id)``."""
    items = as_list(node)
    if items is None:
        return None
    if _is_record(items) and (want is None or items[want[0]] == want[1]):
        return items
    for child in items:
        found = find_record(child, want)
        if found is not None:
            return found
    return None


def _walk_lists(node: object) -> list[list[Any]]:
    items = as_list(node)
    if items is None:
        return []
    return [items, *(child for item in items for child in _walk_lists(item))]


def clip_url(value: Any) -> str | None:
    """Return clip URL, filtering out ``/asb/`` thumbnail redirects."""
    url = https_url(value)
    return None if url and urlsplit(url).path.startswith("/asb/") else url


def discovery_head(payload: Any) -> str:
    """Return redacted 200-char prefix of ``payload`` for error discovery."""
    # 先在分隔符处截断 4KB 再脱敏，避免截断后的 token 片段绕过正则
    try:
        text = json.dumps(payload)
    except TypeError, ValueError:
        text = repr(payload)
    if len(text) > _HEAD_SCRUB_CHARS:
        text = text[:_HEAD_SCRUB_CHARS]
        text = text[: max(text.rfind(d) for d in _HEAD_DELIMITERS) + 1]
    return _TOKEN_RE.sub("<token>", scrub_secrets(text))[:200]


def generation_record(
    rpcid: str,
    payload: Any,
    *,
    workflow_id: str | None = None,
    media_id: str | None = None,
) -> GenerationRecord:
    """Locate and decode the generation record inside a frame payload.

    Raises :class:`WireFormatError` if no record-shaped list exists.
    """
    want: tuple[int, str] | None = None
    if workflow_id is not None:
        want = (0, workflow_id)
    elif media_id is not None:
        want = (2, media_id)
    rec = find_record(payload, want)
    if rec is None:
        raise WireFormatError(
            detail=(
                f"batchexecute {rpcid}: no generation record "
                f"([uuid, uuid, uuid, _, _, [details…], …]) in the reply"
            ),
            remediation_hint=(
                "Flow may already have accepted and billed this generation. Open the "
                "project in Flow before re-running: a blind resubmit can bill twice."
            ),
            route=f"batchexecute:{rpcid}",
            discovery={"rpcid": rpcid, "payload_head": discovery_head(payload)},
        )
    status_cell = as_list(at(rec, 5, 8))
    status: Any = status_cell[0] if status_cell else None
    size: Any = at(rec, 5, 13)
    error_code, error_message = flow_error(status_cell)
    return GenerationRecord(
        workflow_id=rec[0],
        project_id=rec[1],
        media_id=rec[2],
        status=status if isinstance(status, int) else None,
        video_url=clip_url(at(rec, 7, 0, 8)),
        poster_url=https_url(at(rec, 5, 10)),
        size_bytes=size if isinstance(size, int) else None,
        error_code=error_code,
        error_message=error_message,
    )


def generation_records(rpcid: str, payload: Any) -> list[GenerationRecord]:
    """Decode all unique top-level generation records from a multi-output frame payload."""
    records: list[GenerationRecord] = []
    seen_workflows: set[str] = set()

    def _collect(node: object) -> None:
        items = as_list(node)
        if items is None:
            return
        if _is_record(items):
            wf = items[0]
            if wf not in seen_workflows:
                seen_workflows.add(wf)
                records.append(generation_record(rpcid, items, workflow_id=wf))
            return
        for child in items:
            _collect(child)

    _collect(payload)
    if not records:
        raise WireFormatError(
            detail=(
                f"batchexecute {rpcid}: no generation record "
                "([uuid, uuid, uuid, _, _, [details…], …]) in the reply"
            ),
            remediation_hint=(
                "Flow may already have accepted and billed this generation. Open the "
                "project in Flow before re-running: a blind resubmit can bill twice."
            ),
            route=f"batchexecute:{rpcid}",
            discovery={"rpcid": rpcid, "payload_head": discovery_head(payload)},
        )
    return records


def flow_error(status_cell: list[Any] | None) -> tuple[int | None, str | None]:
    """Extract ``(code, text)`` from a failed record's status cell."""
    if not status_cell or len(status_cell) < 2:
        return None, None
    pair = as_list(status_cell[1])
    if pair is None or len(pair) < 2:
        return None, None
    code, text = pair[0], pair[1]
    if not isinstance(code, int) or not isinstance(text, str):
        return None, None
    return code, text


def generation_records_carrying(
    rpcid: str, payload: Any, ids: tuple[str, ...]
) -> list[GenerationRecord]:
    """Find generation records whose request at ``[5][6][1]`` contains any of ``ids``."""
    wanted = set(ids)
    found: list[GenerationRecord] = []
    for node in _walk_lists(payload):
        request = at(node, 5, 6, 1)
        if not _is_record(node) or request is None:
            continue
        if any(s in wanted for s in _strings(request)):
            found.append(generation_record(rpcid, node, workflow_id=node[0]))
    return found


def generation_records_matching(
    rpcid: str, payload: Any, *, project_id: str, prompt: str, model_key: str
) -> list[tuple[GenerationRecord, int | None]]:
    """Find ``(record, created)`` matching project, exact prompt, and model key."""
    found: list[tuple[GenerationRecord, int | None]] = []
    for node in _walk_lists(payload):
        if not _is_record(node) or node[1] != project_id or at(node, 5, 1) != prompt:
            continue
        if model_key in _strings(at(node, 5, 6, 1, 0)):
            created = at(node, 5, 0, 0)
            found.append(
                (
                    generation_record(rpcid, node, workflow_id=node[0]),
                    created if isinstance(created, int) else None,
                )
            )
    return found


def asb_token(url: str | None) -> str | None:
    """Extract opaque media token from an ``/asb/`` URL."""
    try:
        path = urlsplit(url or "").path
    except ValueError:
        return None
    _, sep, rest = path.partition("/asb/")
    token = rest.split("=", 1)[0].split("/", 1)[0]
    return token if sep and token else None


def generation_record_by_poster(
    rpcid: str, payload: Any, token: str
) -> tuple[GenerationRecord, int | None] | None:
    """Find ``(record, created)`` whose poster URL carries ``token``."""
    for node in _walk_lists(payload):
        if _is_record(node) and asb_token(https_url(at(node, 5, 10))) == token:
            created = at(node, 5, 0, 0)
            record = generation_record(rpcid, node, workflow_id=node[0])
            return record, created if isinstance(created, int) else None
    return None


def image_records(rpcid: str, payload: Any) -> list[ImageGenerationRecord]:
    """Decode completed image records from an ``ogiZ0b`` payload."""
    workflow_meta: dict[str, tuple[str, str | None]] = {}
    lists = _walk_lists(payload)
    for node in lists:
        if len(node) < 5 or not isinstance(node[0], str) or not _UUID_RE.match(node[0]):
            continue
        meta = as_list(node[3])
        project_id = node[4]
        if (
            meta is None
            or not isinstance(project_id, str)
            or not _UUID_RE.match(project_id)
        ):
            continue
        title = meta[0] if meta and isinstance(meta[0], str) else None
        workflow_meta[node[0]] = (project_id, title)

    records: list[ImageGenerationRecord] = []
    for node in lists:
        if len(node) < 7:
            continue
        media_id, workflow_id = node[0], node[2]
        if not (
            isinstance(media_id, str)
            and _UUID_RE.match(media_id)
            and isinstance(workflow_id, str)
            and _UUID_RE.match(workflow_id)
        ):
            continue
        container = as_list(node[6])
        if container is None:
            continue
        details = as_list(at(container, 0))
        dims = as_list(at(container, 2))
        if details is None or dims is None or len(details) <= 13 or len(dims) < 2:
            continue
        raw_url = https_url(details[13])
        image_url = full_size_media_url(raw_url) if raw_url else None
        seed, prompt = at(details, 1), at(details, 7)
        width, height = dims[0], dims[1]
        meta = workflow_meta.get(workflow_id)
        if not (
            image_url
            and isinstance(seed, int)
            and isinstance(prompt, str)
            and isinstance(width, int)
            and isinstance(height, int)
            and meta is not None
        ):
            continue
        records.append(
            ImageGenerationRecord(
                media_id=media_id,
                workflow_id=workflow_id,
                project_id=meta[0],
                seed=seed,
                prompt=prompt,
                image_url=image_url,
                dimensions=(width, height),
                display_name=meta[1],
            )
        )
    if not records:
        raise WireFormatError(
            detail=(
                f"batchexecute {rpcid}: no completed image record "
                "([media_uuid, …, workflow_uuid, …, details-with-https-url]) in the reply"
            ),
            route=f"batchexecute:{rpcid}",
            discovery={"rpcid": rpcid, "payload_head": discovery_head(payload)},
        )
    return records
