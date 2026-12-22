"""Unified browser-page ``batchexecute`` RPC helpers."""

import asyncio
import re
from typing import Any, cast

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

from core import (
    CONTENT_SAFETY_REASONS,
    AuthExpiredError,
    ContentPolicyError,
    FlowApiError,
    PermissionDeniedError,
    RateLimitError,
    WireFormatError,
    get_logger,
)

from ..browser import FLOW_URL, is_flow_host, raise_if_known_landing
from ..protocol import (
    EVAL_FETCH_JS,
    PROJECT_READ_RPC,
    SCRAPE_WIZ_JS,
    MediaRecordInfo,
    Tokens,
    build_project_read_payload,
    build_rpc_url_and_body,
    extract_wiz_token,
    find_media_id_by_workflow,
    parse_frames,
    parse_media_record,
    parse_project_read,
    rpc_errors,
)
from ..schemas import ProjectInfo, ProjectRead
from ._mint import mint_page_recaptcha
from .submit_policy import not_sent

log = get_logger(__name__)

_CHARACTER_READ_S = 15.0
CREATE_PROJECT_RPC = "jHPbke"
RENAME_PROJECT_RPC = "o8DA4"
LIST_PROJECTS_RPC = "UpteDb"
DELETE_PROJECT_RPC = "QI2zvc"
_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I
)

mint_recaptcha = mint_page_recaptcha


async def scrape_page_tokens(
    page: Page,
    *,
    ensure_url: str = FLOW_URL,
    at: str = "rpc.tokens",
) -> Tokens:
    """Ensure ``page`` is on Flow and extract ``SNlM0e`` / ``FdrFJe`` / ``cfb2h`` tokens."""
    if not is_flow_host(page.url):
        await page.goto(ensure_url, wait_until="domcontentloaded", timeout=45_000)
        await raise_if_known_landing(page, requested=ensure_url, at=at)

    raw_eval = await page.evaluate(SCRAPE_WIZ_JS)
    tokens_res = cast("dict[str, str]", raw_eval) if isinstance(raw_eval, dict) else {}
    at_token = str(tokens_res.get("at", "")).strip()
    fsid = str(tokens_res.get("fsid", "")).strip() or None
    bl = str(tokens_res.get("bl", "")).strip() or None

    if not at_token:
        try:
            content = await page.content()
        except PlaywrightError as exc:
            log.info("rpc.page_content_unavailable", error=type(exc).__name__)
            content = ""
        at_token = extract_wiz_token(content, "SNlM0e") or ""
        if not fsid:
            fsid = extract_wiz_token(content, "FdrFJe")
        if not bl:
            bl = extract_wiz_token(content, "cfb2h")

    if not at_token:
        raise AuthExpiredError(
            "Signed out of Flow: missing 'at' token in page",
            charged="no",
        )
    return Tokens(at=at_token, fsid=fsid, bl=bl)


async def page_rpc_raw(
    page: Page,
    rpcid: str,
    *,
    payload: list[Any] | None = None,
    body: str | None = None,
    source_path: str = "/",
    tokens: Tokens | None = None,
    billed: bool = False,
) -> str:
    """Execute a ``batchexecute`` RPC via ``fetch`` inside ``page`` and return raw response text."""
    ensure_url = f"https://flow.google.com{source_path}"
    resolved = tokens or await scrape_page_tokens(
        page, ensure_url=ensure_url, at=f"rpc.{rpcid}"
    )
    url, built_body = build_rpc_url_and_body(
        rpcid, resolved, payload, source_path=source_path
    )
    res = cast(
        "dict[str, Any]",
        await page.evaluate(EVAL_FETCH_JS, {"url": url, "body": body or built_body}),
    )
    status = int(res.get("status", 0))
    text = str(res.get("text", ""))
    if status != 200:
        raise FlowApiError(
            f"HTTP {status} from Flow {rpcid}",
            status=status,
            route=f"batchexecute:{rpcid}",
            charged="maybe" if billed else "no",
        )
    return text


async def page_rpc(
    page: Page,
    rpcid: str,
    payload: list[Any] | None = None,
    *,
    body: str | None = None,
    source_path: str = "/",
    tokens: Tokens | None = None,
    billed: bool = False,
) -> Any:
    """Execute a ``batchexecute`` RPC inside ``page`` and return the matching frame payload."""
    text = await page_rpc_raw(
        page,
        rpcid,
        payload=payload,
        body=body,
        source_path=source_path,
        tokens=tokens,
        billed=billed,
    )
    frames = [p for r, p in parse_frames(text) if r == rpcid and p is not None]
    if not frames:
        errors = [
            e
            for e in rpc_errors(text)
            if (e.rpcid == rpcid or not e.rpcid) and (e.code is not None or e.reasons)
        ]
        if errors:
            err = errors[0]
            safety = next((r for r in err.reasons if r in CONTENT_SAFETY_REASONS), None)
            if safety is not None:
                raise ContentPolicyError(
                    detail=f"Flow {rpcid} refused: {safety} (code={err.code})",
                    route=f"batchexecute:{rpcid}",
                )
            reasons = f", reasons={list(err.reasons)}" if err.reasons else ""
            if err.code == 8:
                raise RateLimitError(
                    detail=f"Flow {rpcid} quota exhausted (code={err.code}{reasons})",
                    status=429,
                    code=err.code,
                    route=f"batchexecute:{rpcid}",
                    charged="no",
                    retryable=False,
                    next_action="none",
                    remediation_hint=(
                        "Model quota or rate limit reached; nothing was charged. "
                        "Switch models or wait for quota reset."
                    ),
                )
            if err.code == 7:
                raise PermissionDeniedError(
                    detail=f"Flow {rpcid} permission denied (code={err.code}{reasons})",
                    status=403,
                    code=err.code,
                    route=f"batchexecute:{rpcid}",
                    charged="no",
                    remediation_hint=(
                        "This account cannot use the requested model or feature; nothing was charged. "
                        "Check list_models for available options."
                    ),
                )
            raise FlowApiError(
                f"Flow {rpcid} rejected (code={err.code}{reasons})",
                code=err.code,
                route=f"batchexecute:{rpcid}",
                charged="maybe" if billed else "no",
            )
        raise WireFormatError(
            f"Missing {rpcid} frame in Flow response",
            route=f"batchexecute:{rpcid}",
            charged="maybe" if billed else "no",
        )
    return frames[0]


async def read_project_direct(page: Page, project_id: str) -> ProjectRead:
    """直连调用 ``Zzl0ze`` 读取项目角色与可用音色列表。"""
    frame = await page_rpc(
        page,
        PROJECT_READ_RPC,
        build_project_read_payload(project_id),
        source_path=f"/project/{project_id}",
    )
    return parse_project_read(frame, project_id=project_id)


async def resolve_project_characters(
    page: Page,
    project_id: str,
    entity_ids: tuple[str, ...],
    entity_names: tuple[str, ...],
) -> tuple[tuple[str, str], ...]:
    """解析角色引用为去重后的 ``(entity_id, display_name)`` 元组。"""
    if not entity_ids and not entity_names:
        return ()
    if (
        len(entity_ids) == len(entity_names) > 0
        and all(entity_ids)
        and all(entity_names)
    ):
        return tuple(zip(entity_ids, entity_names, strict=True))
    try:
        project = await asyncio.wait_for(
            read_project_direct(page, project_id), _CHARACTER_READ_S
        )
    except Exception as exc:
        raise not_sent(f"character_read:{type(exc).__name__}") from exc

    resolved: list[tuple[str, str]] = []
    seen_ids: set[str] = set()
    for wanted_id in entity_ids:
        matches = [c for c in project.characters if c.entity_id == wanted_id]
        if len(matches) != 1:
            raise not_sent(f"character_matches:{len(matches)}")
        if matches[0].entity_id not in seen_ids:
            seen_ids.add(matches[0].entity_id)
            resolved.append((matches[0].entity_id, matches[0].display_name))
    for wanted_name in entity_names:
        wanted = wanted_name.strip().casefold()
        matches = [
            c for c in project.characters if c.display_name.strip().casefold() == wanted
        ]
        if len(matches) != 1:
            raise not_sent(f"character_matches:{len(matches)}")
        if matches[0].entity_id not in seen_ids:
            seen_ids.add(matches[0].entity_id)
            resolved.append((matches[0].entity_id, matches[0].display_name))
    log.info("direct.character_resolved", source="project_read", count=len(resolved))
    return tuple(resolved)


async def fetch_media_record(
    page: Page,
    project_id: str,
    media_id: str,
    *,
    tokens: Tokens | None = None,
) -> MediaRecordInfo:
    """读取媒体记录（as29s）；若传入 workflow_id 导致 code=5 则经 Zzl0ze 反查主 ID。"""
    source_path = f"/project/{project_id}"
    try:
        frame = await page_rpc(
            page, "as29s", [media_id], source_path=source_path, tokens=tokens
        )
    except FlowApiError as exc:
        if exc.code != 5:
            raise
        proj_frame = await page_rpc(
            page,
            "Zzl0ze",
            [f"projects/{project_id}"],
            source_path=source_path,
            tokens=tokens,
        )
        canonical_id = find_media_id_by_workflow(
            proj_frame, project_id=project_id, workflow_id=media_id
        )
        if not canonical_id:
            raise FlowApiError(
                detail=f"Media {media_id!r} not found in project {project_id!r}.",
                code=5,
                route="batchexecute:as29s",
                charged="no",
                remediation_hint="Check media_id and project_id.",
            ) from exc
        frame = await page_rpc(
            page, "as29s", [canonical_id], source_path=source_path, tokens=tokens
        )
    return parse_media_record(frame)


async def rename_project_direct(page: Page, project_id: str, title: str) -> None:
    """直连调用 ``o8DA4`` 重命名 Flow 项目。"""
    frame = await page_rpc(
        page,
        RENAME_PROJECT_RPC,
        [f"projects/{project_id}", [title], [["project_title"]], [None, 22]],
        source_path=f"/project/{project_id}",
    )
    echo = frame if isinstance(frame, list) else []
    echoed: object = echo[0] if echo else None
    if echoed != title:
        raise WireFormatError(
            detail=f"{RENAME_PROJECT_RPC} echoed title {echoed!r}, expected {title!r}",
            route=f"batchexecute:{RENAME_PROJECT_RPC}",
        )
    log.info("direct.project_renamed", project_id=project_id)


async def create_project_direct(page: Page, title: str) -> ProjectInfo:
    """直连调用 ``jHPbke`` 创建 Flow 项目并按需重命名。"""
    frame = await page_rpc(
        page,
        CREATE_PROJECT_RPC,
        ["projects/*", [None, [title]], [None, 22]],
        source_path="/",
    )
    reply = frame if isinstance(frame, list) else []
    project_id: object = reply[0] if reply else None
    if not isinstance(project_id, str) or not _UUID_RE.fullmatch(project_id):
        raise WireFormatError(
            detail=f"{CREATE_PROJECT_RPC} reply carried no project id: {str(frame)[:200]}",
            route=f"batchexecute:{CREATE_PROJECT_RPC}",
        )
    names = reply[1] if len(reply) > 1 and isinstance(reply[1], list) else []
    created: object = names[0] if names else None
    if title and created != title:
        await rename_project_direct(page, project_id, title)
        created = title
    log.info("direct.project_created", project_id=project_id)
    return ProjectInfo(project_id=project_id, title=str(created or ""))


async def list_projects_direct(page: Page, *, limit: int = 21) -> list[ProjectInfo]:
    """直连调用 ``UpteDb`` 列出账号下的 Flow 项目。"""
    frame = await page_rpc(page, LIST_PROJECTS_RPC, [None, limit], source_path="/")
    rows = (
        frame[0]
        if isinstance(frame, list) and frame and isinstance(frame[0], list)
        else []
    )
    projects: list[ProjectInfo] = []
    for row in rows:
        if not (isinstance(row, list) and row):
            continue
        pid = row[0]
        if not isinstance(pid, str) or not _UUID_RE.fullmatch(pid):
            continue
        meta = row[1] if len(row) > 1 and isinstance(row[1], list) else []
        title = str(meta[0]) if meta and meta[0] is not None else ""
        projects.append(ProjectInfo(project_id=pid, title=title))
    return projects


async def delete_project_direct(page: Page, project_id: str) -> None:
    """直连调用 ``QI2zvc`` 删除 Flow 项目。"""
    await page_rpc(
        page, DELETE_PROJECT_RPC, [f"projects/{project_id}"], source_path="/"
    )
    log.info("direct.project_deleted", project_id=project_id)

async def page_tokens(page: Page, project_id: str, *, at: str) -> Tokens:
    """获取项目页的 Flow shell token，失败时转为 NotSent 信号。"""
    try:
        return await scrape_page_tokens(
            page,
            ensure_url=f"{FLOW_URL}project/{project_id}",
            at=at,
        )
    except AuthExpiredError as exc:
        raise not_sent("signed_out_shell", auth=True) from exc
    except Exception as exc:
        raise not_sent(f"page_tokens:{type(exc).__name__}") from exc
