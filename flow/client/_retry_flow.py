"""The refusal retry loop: one direct attempt, at most one retry, and typed errors."""

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Protocol

from core import (
    AuthExpiredError,
    FlowApiError,
    GFlowError,
    WafRejectionError,
    get_logger,
)

from ..http import (
    BrowserVisibility,
    DirectAttemptEnded,
    Indeterminate,
    NotSent,
    RetryDirect,
    RetryStep,
    Stop,
    VisibilitySetting,
    next_step,
)
from ..schemas import (
    GeneratedImage,
    GenerateImageRequest,
    GenerationCheckpoint,
    GenerationCheckpointObserver,
    GenerationPhase,
    ImageRef,
)
from ._session import RelaunchFailed

__all__ = [
    "REFUSAL_RETRY_NOTICE",
    "BeforeSubmit",
    "DirectImages",
    "DirectUploads",
    "RetryHost",
    "run_with_retry",
    "waf_refusal_final",
]


def waf_refusal_final(*, reason: str = "UNUSUAL_ACTIVITY") -> WafRejectionError:
    """Terminal refusal error when both submit attempts are refused by Flow."""
    remediation = (
        "Both attempts were refused and nothing was charged. "
        "Wait 30-60 minutes before retrying, or retry with --browser-visibility headed."
    )
    detail = "Flow refused 2 submit attempts" + (f": {reason}" if reason else "")
    return WafRejectionError(
        detail,
        remediation_hint=remediation,
        retryable=False,
        charged="no",
        next_action="none",
    )


log = get_logger(__name__)

BeforeSubmit = Callable[[], None]

_TORN_DOWN = NotSent("torn_down")

REFUSAL_RETRY_NOTICE = "Flow refused the token; retrying once from a fresh browser"


class RetryHost(Protocol):
    """Client interface supporting visibility-aware browser relaunch."""

    visibility: BrowserVisibility
    relaunch_generation: int

    async def relaunch(
        self, visibility: BrowserVisibility, *, unless_since: int | None = None
    ) -> None: ...


class DirectImages(Protocol):
    """Transport with direct image generation."""

    async def generate_images(
        self,
        *,
        project_id: str | None,
        request: GenerateImageRequest,
        on_before_submit: BeforeSubmit | None = None,
    ) -> list[GeneratedImage]: ...


class DirectUploads(Protocol):
    """Transport with direct reference upload."""

    async def upload_reference(
        self, *, project_id: str, path: Path
    ) -> ImageRef | None: ...


async def run_with_retry[T](
    host: RetryHost,
    *,
    direct: Callable[[BeforeSubmit | None], Awaitable[T]],
    setting: VisibilitySetting,
    on_checkpoint: GenerationCheckpointObserver | None = None,
    observe: Callable[[T, bool], T] | None = None,
) -> T:
    """Run ``direct`` and apply ``next_step`` until done or stop."""

    emit = _Checkpoints(on_checkpoint)
    hook = None if on_checkpoint is None else emit.submit_attempted
    refused: str | None = None

    def done(result: T) -> T:
        return result if observe is None else observe(result, refused is not None)

    while True:
        generation = host.relaunch_generation
        try:
            return done(await direct(hook))
        except DirectAttemptEnded as exc:
            ended = exc
        if ended.outcome == _TORN_DOWN and host.relaunch_generation != generation:
            continue  # 等待了其他任务的重启，未发送过请求，在新传输上重跑
        step = next_step(ended.outcome, setting=setting, retried=refused is not None)
        if isinstance(step, RetryDirect):
            await _relaunch_after_refusal(host, step, ended, emit, generation)
            refused = _reason(ended)
            continue
        raise _stop_error(step, ended, emit) from ended


class _Checkpoints:
    def __init__(self, observer: GenerationCheckpointObserver | None) -> None:
        self._observer = observer

    def __call__(self, phase: GenerationPhase) -> None:
        if self._observer is not None:
            self._observer(GenerationCheckpoint(phase=phase))

    def submit_attempted(self) -> None:
        self("submit_attempted")


async def _relaunch_after_refusal(
    host: RetryHost,
    step: RetryDirect,
    ended: DirectAttemptEnded,
    emit: _Checkpoints,
    generation: int,
) -> None:
    """Mark job as not charged and relaunch browser unless already relaunched."""
    emit("submit_refused")
    log.warning(
        "mint.retried",
        detail=REFUSAL_RETRY_NOTICE,
        visibility=step.visibility.value,
        new_process=True,
    )
    try:
        await host.relaunch(step.visibility, unless_since=generation)
    except RelaunchFailed as failed:
        raise _naming_refusal(failed, _reason(ended)) from failed


def _naming_refusal(failed: RelaunchFailed, refused: str) -> RelaunchFailed:
    return RelaunchFailed(
        f"{failed.detail}; Flow had refused the token before it ({refused})"
    )


def _reason(ended: DirectAttemptEnded) -> str:
    outcome = ended.outcome
    if isinstance(outcome, Indeterminate):
        return outcome.cause
    return outcome.reason


def _stop_error(
    step: RetryStep, ended: DirectAttemptEnded, emit: _Checkpoints
) -> GFlowError:
    """Build the final error for a stopped retry attempt."""
    if not isinstance(step, Stop):  # pragma: no cover
        raise AssertionError(f"unexpected step {step!r} for an ended attempt")
    outcome = ended.outcome
    if step.kind == "waf_final":
        emit("submit_refused")
        return waf_refusal_final(reason=_reason(ended))
    if step.kind == "reauth":
        return AuthExpiredError(
            detail=(
                f"Flow's saved session for this profile is signed out ({_reason(ended)}); "
                "nothing was sent."
            ),
            route="direct_http.shell",
            charged="no",
        )
    if step.kind == "not_sent":
        if ended.error is not None:
            return ended.error
        return FlowApiError(
            detail=f"Direct request was not sent ({_reason(ended)}).",
            route="direct_http",
            charged="no",
        )
    if ended.error is None:  # pragma: no cover
        raise AssertionError(
            f"an attempt ended past the send carries its error: {outcome!r}"
        )
    ended.error.retryable = False
    if ended.error.charged == "no":
        ended.error.charged = "maybe"
    return ended.error
