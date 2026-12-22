"""直连提交策略：提交结果类型、响应分类与重试决策。"""

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, Protocol

from core import (
    CONTENT_SAFETY_REASONS,
    ContentPolicyError,
    GFlowError,
    PermissionDeniedError,
    RateLimitError,
    WireFormatError,
)

from ..protocol import (
    UNUSUAL_ACTIVITY_REASON,
    RpcError,
    find_record,
    image_records,
    parse_frames,
    rpc_errors,
)

MAX_IN_FLIGHT: int = 4  # 单进程在途直连请求上限
START_RATE_WINDOW_S: float = 120.0
REARM_GAP_SECONDS: float = 600.0  # 空闲页超时重武装阈值

_GRPC_PERMISSION_DENIED = 7
_GRPC_RESOURCE_EXHAUSTED = 8
_QUOTA_KEYWORDS = (
    "QUOTA",
    "RESOURCE_EXHAUSTED",
    "DAILY_LIMIT",
    "RATE_LIMIT",
    "LIMIT_EXCEEDED",
)
_PERMISSION_KEYWORDS = (
    "PERMISSION_DENIED",
    "ENTITLEMENT",
    "SUBSCRIPTION",
    "PLAN_REQUIRED",
    "TIER_",
    "NOT_ALLOWED",
    "UNSUPPORTED_MODEL",
)


class BrowserVisibility(StrEnum):
    HEADLESS = "headless"
    HEADED = "headed"


class VisibilitySetting(StrEnum):
    AUTO = "auto"
    HEADLESS = "headless"
    HEADED = "headed"


@dataclass(frozen=True)
class NotSent:
    reason: str
    auth: bool = False


@dataclass(frozen=True)
class Accepted:
    body: str


@dataclass(frozen=True)
class RefusedNotBilled:
    rpcid: str
    reason: str


@dataclass(frozen=True)
class Indeterminate:
    rpcid: str
    cause: str
    status: int | None = None
    reasons: tuple[str, ...] = ()
    code: int | None = None


SubmitOutcome = NotSent | Accepted | RefusedNotBilled | Indeterminate
EndedOutcome = NotSent | RefusedNotBilled | Indeterminate


class DirectAttemptEnded(Exception):  # noqa: N818
    """非 Accepted 的直连尝试结果信号。"""

    def __init__(
        self, outcome: EndedOutcome, *, error: GFlowError | None = None
    ) -> None:
        super().__init__(type(outcome).__name__)
        self.outcome = outcome
        self.error = error


def not_sent(
    reason: str, *, auth: bool = False, error: GFlowError | None = None
) -> DirectAttemptEnded:
    return DirectAttemptEnded(NotSent(reason, auth=auth), error=error)


@dataclass(frozen=True)
class Done:
    pass


@dataclass(frozen=True)
class RetryDirect:
    visibility: BrowserVisibility


StopKind = Literal["waf_final", "reconcile", "reauth", "not_sent"]


@dataclass(frozen=True)
class Stop:
    kind: StopKind


RetryStep = Done | RetryDirect | Stop


def launch_visibility(setting: VisibilitySetting) -> BrowserVisibility:
    if setting == VisibilitySetting.HEADED:
        return BrowserVisibility.HEADED
    return BrowserVisibility.HEADLESS


def _has_generation_record(body: str) -> bool:
    frames = parse_frames(body)
    for frame_rpcid, payload in frames:
        if payload is None:
            continue
        if find_record(payload) is not None:
            return True
        try:
            if image_records(frame_rpcid, payload):
                return True
        except WireFormatError:
            pass
    return False


def classify_reply(
    rpcid: str,
    status: int | None,
    body: str | None = None,
) -> SubmitOutcome:
    """将 batchexecute HTTP 响应分类为 SubmitOutcome，内容安全拒收直接抛出 ContentPolicyError。"""
    if status is None:
        return Indeterminate(rpcid=rpcid, cause="timeout after send", status=None)

    raw_body = body or ""
    matching_errors = [err for err in rpc_errors(raw_body) if err.rpcid == rpcid]
    _raise_content_refusal(rpcid, matching_errors)

    if status != 200:
        return Indeterminate(rpcid=rpcid, cause=f"HTTP {status}", status=status)

    if matching_errors:
        return _classify_rpc_errors(rpcid, raw_body, matching_errors)

    if not _has_rpc_frame(raw_body, rpcid):
        return Indeterminate(
            rpcid=rpcid,
            cause="unparseable reply or missing rpc frame",
            status=status,
        )

    return Accepted(body=raw_body)


def _has_rpc_frame(body: str, rpcid: str) -> bool:
    return any(f[0] == rpcid and f[1] is not None for f in parse_frames(body))


def _raise_content_refusal(rpcid: str, errors: list[RpcError]) -> None:
    for err in errors:
        safety = next((r for r in err.reasons if r in CONTENT_SAFETY_REASONS), None)
        if safety is not None:
            raise ContentPolicyError(
                detail=f"Flow refused the submit: {safety} (gRPC {err.code})",
                route=f"batchexecute:{rpcid}",
            )


def _raise_terminal_rpc_error(rpcid: str, err: RpcError) -> None:
    reasons_upper = tuple(r.upper() for r in err.reasons)
    reason_text = ", ".join(err.reasons) if err.reasons else f"gRPC {err.code}"
    if err.code == _GRPC_RESOURCE_EXHAUSTED or any(
        kw in r for r in reasons_upper for kw in _QUOTA_KEYWORDS
    ):
        raise RateLimitError(
            detail=f"Flow {rpcid} quota exhausted: {reason_text}",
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
    if err.code == _GRPC_PERMISSION_DENIED or any(
        kw in r for r in reasons_upper for kw in _PERMISSION_KEYWORDS
    ):
        raise PermissionDeniedError(
            detail=f"Flow {rpcid} permission denied: {reason_text}",
            status=403,
            code=err.code,
            route=f"batchexecute:{rpcid}",
            remediation_hint=(
                "This account cannot use the requested model or feature; nothing was charged. "
                "Check list_models for available options."
            ),
        )


def _classify_rpc_errors(
    rpcid: str, raw_body: str, errors: list[RpcError]
) -> SubmitOutcome:
    err = errors[0]
    if len(errors) == 1 and UNUSUAL_ACTIVITY_REASON in err.reasons:
        if _has_generation_record(raw_body):
            return Indeterminate(
                rpcid=rpcid,
                cause="refusal error frame accompanied by generation record",
                status=200,
            )
        return RefusedNotBilled(rpcid=rpcid, reason=UNUSUAL_ACTIVITY_REASON)
    if not _has_generation_record(raw_body):
        _raise_terminal_rpc_error(rpcid, err)
    return Indeterminate(
        rpcid=rpcid,
        cause=f"rpc error: {err.reasons or [err.code]}",
        status=200,
        reasons=tuple(r for e in errors for r in e.reasons),
        code=err.code,
    )


def next_step(
    outcome: SubmitOutcome,
    *,
    setting: VisibilitySetting,
    retried: bool,
) -> RetryStep:
    if isinstance(outcome, Accepted):
        return Done()

    if isinstance(outcome, RefusedNotBilled):
        if not retried:
            return RetryDirect(launch_visibility(setting))
        return Stop("waf_final")

    if isinstance(outcome, Indeterminate):
        return Stop("reconcile")

    if outcome.auth:
        return Stop("reauth")

    return Stop("not_sent")


def needs_rearm(*, last_mint_wall: float | None, now_wall: float) -> bool:
    if last_mint_wall is None:
        return False
    return (now_wall - last_mint_wall) > REARM_GAP_SECONDS


def starts_exceed(
    history: Iterable[float],
    now: float,
    *,
    limit: int = 8,
    window_s: float = START_RATE_WINDOW_S,
) -> bool:
    count = sum(1 for ts in history if 0.0 <= (now - ts) <= window_s)
    return count > limit


class RecaptchaTokenSource(Protocol):
    async def mint(self, action: str) -> str: ...
