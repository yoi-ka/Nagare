"""MCP 工具共用辅助：异常封装、限流、profile 校验、路径约束与输入校验。"""

import asyncio
import functools
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from auth import (
    NoDefaultProfileError,
    NoProfilesError,
    resolve_profile,
)
from core import (
    GFlowError,
    RateLimitError,
    get_logger,
    get_settings,
    is_retryable,
    outcome_members,
)
from flow.schemas import is_media_uuid
from services import FLOW_ID_RE as _FLOW_ID_RE

log = get_logger()

DEFAULT_PROFILE = "default"

_OUT_FILE_DESCRIPTION = (
    "Optional output file path within the configured output directory."
)
OutFileParam = Annotated[str | None, Field(description=_OUT_FILE_DESCRIPTION)]

_WAIT_DESCRIPTION = (
    "true (default): block until done. false: run in background and return "
    "{status: 'pending', task_id} (poll via tasks/get, cancel via tasks/cancel)."
)
WaitParam = Annotated[bool, Field(description=_WAIT_DESCRIPTION)]

_ENTITIES_DESCRIPTION = (
    "Character entity IDs to attach; pair each with its display name at the same index "
    "in reference_entity_names."
)
ImageEntitiesParam = Annotated[
    list[str] | None, Field(description=_ENTITIES_DESCRIPTION)
]
VideoEntitiesParam = Annotated[
    list[str] | None,
    Field(description=_ENTITIES_DESCRIPTION + " Requires mode='r2v'."),
]
EntityNamesParam = Annotated[
    list[str] | None,
    Field(description="Display names matching reference_entities by index."),
]

_BUCKET_CAPACITY = 8
_BUCKET_REFILL_RATE = 1 / 20  # 每 20 秒补充 1 个令牌


class TokenBucket:
    """生成工具的令牌桶限流器。"""

    def __init__(
        self, capacity: int = _BUCKET_CAPACITY, refill_rate: float = _BUCKET_REFILL_RATE
    ):
        self._capacity = capacity
        self._tokens = float(capacity)
        self._refill_rate = refill_rate
        self._last_refill = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self) -> bool:
        """尝试获取一个令牌，成功返回 True，限流返回 False。"""
        async with self._lock:
            now = time.monotonic()
            elapsed = now - self._last_refill
            self._tokens = min(
                self._capacity, self._tokens + elapsed * self._refill_rate
            )
            self._last_refill = now

            if self._tokens >= 1:
                self._tokens -= 1
                return True
            return False


rate_limiter = TokenBucket()

_BAD_PARAM_TYPE = "urn:nagare:error:bad-parameter"
_CONFIRMATION_REQUIRED_TYPE = "urn:nagare:error:confirmation-required"
_UNKNOWN_ERROR_TYPE = "urn:nagare:error:unknown"


def bad_param(title: str, detail: str) -> dict[str, Any]:
    """构建标准 RFC 9457 参数错误（400）信封。"""
    return {
        "status": "error",
        "error": {
            "type": _BAD_PARAM_TYPE,
            "title": title,
            "status": 400,
            "detail": detail,
            **outcome_members("no", "fix_input"),
        },
    }


def confirmation_required(detail: str, remediation_hint: str) -> dict[str, Any]:
    """构建需要显式确认的 400 错误信封。"""
    return {
        "status": "error",
        "error": {
            "type": _CONFIRMATION_REQUIRED_TYPE,
            "title": "Confirmation required",
            "status": 400,
            "detail": detail,
            "remediation_hint": remediation_hint,
            **outcome_members("no", "fix_input"),
        },
    }


def error_payload(error: dict[str, Any]) -> dict[str, Any]:
    return {"status": "error", "error": error}


def _format_mcp_error(exc: GFlowError) -> str:
    error_class = type(exc).__name__
    main_msg = exc.detail if exc.detail else exc.title
    if exc.remediation_hint:
        return f"[{error_class}] {main_msg} (Remediation: {exc.remediation_hint})"
    return f"[{error_class}] {main_msg}"


def gflow_error_dict(exc: GFlowError) -> dict[str, Any]:
    return {
        **exc.to_problem_details(),
        "message": _format_mcp_error(exc),
        "retryable": is_retryable(exc),
    }


def rate_limited_envelope() -> dict[str, Any]:
    err = RateLimitError(
        "Generation rate limit reached (token bucket: capacity 8, "
        "refill 1 per 20 s). Please wait before making another request."
    )
    return {"status": "rate_limited", "error": gflow_error_dict(err)}


async def acquire_rate_limit(tool_name: str) -> dict[str, Any] | None:
    """尝试获取生成限流令牌，超限时记录日志并返回限流信封。"""
    if await rate_limiter.acquire():
        return None
    log.warning("mcp.tool.rate_limited", tool=tool_name)
    return rate_limited_envelope()


def masked_unexpected_dict(exc: Exception) -> dict[str, Any]:
    """脱敏非预期异常，仅向客户端暴露异常类名。"""
    detail = f"Unexpected {type(exc).__name__}; details were logged server-side."
    return {
        "type": _UNKNOWN_ERROR_TYPE,
        "title": "Unexpected Error",
        "status": 500,
        "detail": detail,
        "message": detail,
        **outcome_members("maybe", "none"),
    }


def guarded(
    fn: Callable[..., Awaitable[dict[str, Any]]],
) -> Callable[..., Awaitable[dict[str, Any]]]:
    """统一捕获 MCP 工具异常并转为结构化错误信封。"""

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            return await fn(*args, **kwargs)
        except GFlowError as exc:
            log.error("mcp.tool.gflow_error", tool=fn.__name__, error=str(exc))
            return error_payload(gflow_error_dict(exc))
        except Exception as exc:  # noqa: BLE001
            log.exception("mcp.tool.unexpected_error", tool=fn.__name__, exc_info=exc)
            return error_payload(masked_unexpected_dict(exc))

    return wrapper


def resolve_and_validate_profile(profile: str) -> str | dict[str, Any]:
    """解析并校验 profile 名称，失败时返回错误信封。"""
    try:
        target: str | None = None if profile == DEFAULT_PROFILE else profile
        resolved = resolve_profile(target)
    except NoProfilesError:
        return {
            "status": "error",
            "error": {
                "type": "urn:nagare:error:no-profile",
                "title": "No Profile Found",
                "status": 400,
                "detail": (
                    "No Nagare profiles found. Enable CDP (NAGARE_BROWSER_CDP_URL) "
                    "or create a local profile."
                ),
                **outcome_members("no", "reauth"),
            },
        }
    except NoDefaultProfileError as exc:
        return {
            "status": "error",
            "error": {
                "type": "urn:nagare:error:no-default-profile",
                "title": "No Default Profile",
                "status": 400,
                "detail": (
                    f"Multiple profiles exist ({', '.join(exc.available)}) and none is default. "
                    "Pass profile=<name> or set NAGARE_PROFILE."
                ),
                "available_profiles": exc.available,
                **outcome_members("no", "fix_input"),
            },
        }

    # 防止路径穿越指向 home 之外的 user-data-dir
    if Path(resolved).name != resolved:
        return bad_param(
            "Invalid Profile", f"Profile {resolved!r} is not a profile name."
        )
    settings = get_settings()
    profile_dir = settings.profile_subdir(resolved)
    if not settings.browser_cdp_url and not profile_dir.exists():
        return {
            "status": "error",
            "error": {
                "type": "urn:nagare:error:no-profile",
                "title": "Profile Directory Not Found",
                "status": 400,
                "detail": (
                    f"Profile {resolved!r} directory not found: {profile_dir}. "
                    "Enable CDP or create the profile first."
                ),
                **outcome_members("no", "reauth"),
            },
        }

    log.debug("mcp.tool.profile_resolved", requested=profile, resolved=resolved)
    return resolved


def confine_to_output_dir(value: str) -> Path:
    """将调用方传入路径限制在配置的 output_dir 内。"""
    base = get_settings().output_dir.resolve()
    candidate = (base / Path(value)).resolve()
    if not candidate.is_relative_to(base):
        raise ValueError(
            f"path {value!r} is outside the configured output directory; pass a path relative to it"
        )
    return candidate


def resolve_out_dir(out_dir: str | None) -> Path | None | dict[str, Any]:
    """校验并解析受限于 output_dir 的输出目录路径。"""
    if out_dir is None:
        return None
    try:
        return confine_to_output_dir(out_dir)
    except ValueError as exc:
        return bad_param("Invalid out_dir", str(exc))


def resolve_out_file(out_file: str | None) -> str | None | dict[str, Any]:
    """校验并解析受限于 output_dir 的输出文件路径。"""
    if out_file is None:
        return None
    if not out_file.strip():
        return bad_param(
            "Invalid Output", "out_file must name a file inside the output directory."
        )
    try:
        path = confine_to_output_dir(out_file)
    except ValueError as exc:
        return bad_param("Invalid Output", str(exc))
    if path.is_dir() or path == get_settings().output_dir.resolve():
        return bad_param(
            "Invalid Output", f"Output '{out_file}' is a directory, not a file."
        )
    return str(path)


def validate_project(project: str | None) -> dict[str, Any] | None:
    if project is not None and not _FLOW_ID_RE.fullmatch(project):
        return bad_param(
            "Invalid Project Id",
            f"Project id '{project}' is not a valid Flow project id.",
        )
    return None


def resolve_image_path(
    raw: str, *, title: str, label: str
) -> tuple[str | None, dict[str, Any] | None]:
    path = Path(raw).resolve()
    if not path.is_file():
        return None, bad_param(
            title, f"{label} '{raw}' does not exist or is not a file."
        )
    return str(path), None


def resolve_image_references(
    reference_images: list[str],
) -> tuple[dict[str, list[str]] | None, dict[str, Any] | None]:
    refs: list[str] = []
    ref_paths: list[str] = []
    for ref in reference_images:
        if is_media_uuid(ref):
            refs.append(ref)
            continue
        resolved, err = resolve_image_path(
            ref, title="Invalid Reference Image", label="Reference image path"
        )
        if err is not None:
            return None, err
        assert resolved is not None
        ref_paths.append(resolved)
    return {"refs": refs, "ref_paths": ref_paths}, None


__all__ = [
    "DEFAULT_PROFILE",
    "EntityNamesParam",
    "ImageEntitiesParam",
    "OutFileParam",
    "TokenBucket",
    "VideoEntitiesParam",
    "WaitParam",
    "acquire_rate_limit",
    "bad_param",
    "confine_to_output_dir",
    "confirmation_required",
    "error_payload",
    "gflow_error_dict",
    "guarded",
    "log",
    "masked_unexpected_dict",
    "outcome_members",
    "rate_limited_envelope",
    "rate_limiter",
    "resolve_and_validate_profile",
    "resolve_image_path",
    "resolve_image_references",
    "resolve_out_dir",
    "resolve_out_file",
    "validate_project",
]
