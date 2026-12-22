"""batchexecute 写入网关：按阶段追踪提交状态，进入 client.send 后任何失败均为 Indeterminate。"""

import asyncio
import contextlib
import time
from collections import deque
from collections.abc import AsyncGenerator, Callable
from types import TracebackType
from typing import Any, cast

from playwright.async_api import Page

from core import (
    ContentPolicyError,
    GFlowError,
    NetworkError,
    PermissionDeniedError,
    RateLimitError,
    get_logger,
    redact_sensitive_text,
)

from ..protocol import (
    EVAL_FETCH_JS,
    Tokens,
    build_rpc_url_and_body,
    extract_submit_refusal,
)
from .submit_policy import (
    MAX_IN_FLIGHT,
    START_RATE_WINDOW_S,
    Accepted,
    DirectAttemptEnded,
    Indeterminate,
    NotSent,
    RecaptchaTokenSource,
    RefusedNotBilled,
    classify_reply,
    not_sent,
    starts_exceed,
)

log = get_logger(__name__)

_RpcSpec = tuple[str, str, str, str]  # (rpcid, reCAPTCHA action, noun, reconcile_hint)

WRITE_RPCIDS = frozenset(
    {
        "ogiZ0b",
        "maseQ",
        "YhhmEf",
        "eb1hJf",
        "nprQif",
        "MZZa6b",
        "SPrCad",
        "p0UkFb",
        "fZytfe",
        "jIps6",
    }
)


def _first_line(exc: BaseException) -> str:
    # 先脱敏再截断，避免截断破坏敏感模式匹配
    return redact_sensitive_text((str(exc).strip().splitlines() or [""])[0])[:160]


class SubmitAttempt:
    """单次计费写入的生命周期上下文；进入 send_page 后 sent 置为 True。"""

    def __init__(
        self,
        spec: _RpcSpec,
        token_source: RecaptchaTokenSource,
        *,
        on_before_submit: Callable[[], None] | None = None,
    ) -> None:
        self.spec = spec
        self.sent = False
        self._token_source = token_source
        self._on_before_submit = on_before_submit

    async def __aenter__(self) -> SubmitAttempt:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if not self.sent or not isinstance(exc, Exception):
            return
        if isinstance(exc, (ContentPolicyError, RateLimitError, PermissionDeniedError)):
            return
        if isinstance(exc, DirectAttemptEnded) and not isinstance(exc.outcome, NotSent):
            return
        outcome = Indeterminate(
            rpcid=self.spec[0], cause=f"{type(exc).__name__} ({_first_line(exc)})"
        )
        if isinstance(exc, GFlowError):
            exc.retryable = False
            log.warning(
                "direct.indeterminate", rpcid=outcome.rpcid, cause=outcome.cause
            )
            raise DirectAttemptEnded(outcome, error=exc) from exc
        raise self._ended(outcome) from exc

    async def mint(self) -> str:
        try:
            return await self._token_source.mint(self.spec[1])
        except DirectAttemptEnded:
            raise
        except Exception as exc:
            detail = _first_line(exc)
            reason = (
                f"mint_failure:{type(exc).__name__}: {detail}"
                if detail
                else f"mint_failure:{type(exc).__name__}"
            )
            raise not_sent(
                reason, error=exc if isinstance(exc, GFlowError) else None
            ) from exc

    async def send_page(
        self,
        page: Page,
        rpcid: str,
        source_path: str,
        tokens: Tokens,
        body: str,
        *,
        timeout_s: float = 180.0,
    ) -> tuple[int, str]:
        """在已武装页面内同源 fetch 发送写入请求并分类响应。"""
        if rpcid not in WRITE_RPCIDS:
            msg = f"refusing to send {rpcid!r}: not a measured batchexecute write"
            raise ValueError(msg)
        if self._on_before_submit is not None:
            self._on_before_submit()
        url, _ = build_rpc_url_and_body(
            rpcid, tokens, None, source_path=source_path
        )
        self.sent = True
        raw_res = await asyncio.wait_for(
            page.evaluate(EVAL_FETCH_JS, {"url": url, "body": body}),
            timeout=timeout_s,
        )
        res = cast("dict[str, Any]", raw_res) if isinstance(raw_res, dict) else {}
        status = int(res.get("status", 0))
        text = str(res.get("text", ""))
        self._classify_and_check(rpcid, status, text)
        return status, text

    def _classify_and_check(self, rpcid: str, status: int, text: str) -> None:
        outcome = classify_reply(rpcid, status, text)
        if isinstance(outcome, Accepted):
            return
        if isinstance(outcome, RefusedNotBilled):
            raise DirectAttemptEnded(
                outcome, error=extract_submit_refusal(text, (rpcid,))
            )
        if isinstance(outcome, Indeterminate):
            raise self._ended(outcome)
        raise DirectAttemptEnded(outcome)  # pragma: no cover

    def _ended(self, outcome: Indeterminate) -> DirectAttemptEnded:
        rpcid, _, noun, hint = self.spec
        log.warning("direct.indeterminate", rpcid=rpcid, cause=outcome.cause)
        return DirectAttemptEnded(
            outcome,
            error=NetworkError(
                detail=f"{outcome.cause} on an {noun}; not resent",
                status=outcome.status,
                route=f"batchexecute:{rpcid}",
                next_action="reconcile",
                remediation_hint=hint,
            ),
        )


class InFlightGate:
    """并发写入准入闸门；quiesce() 会阻塞新请求并等待在途请求完成，禁止在 slot 内重入。"""

    def __init__(self, *, clock: Callable[[], float] = time.time) -> None:
        self._slots = asyncio.Semaphore(MAX_IN_FLIGHT)
        self._open = asyncio.Event()
        self._open.set()
        self._idle = asyncio.Event()
        self._idle.set()
        self._in_flight = 0
        self._quiescing = 0
        self._clock = clock
        self._starts: deque[float] = deque()
        self._warned_at: float | None = None

    @contextlib.asynccontextmanager
    async def slot(self) -> AsyncGenerator[None]:
        # 先抢占信号量再检查开启状态，防止 quiesce 期间排队的请求被放行
        while True:
            await self._slots.acquire()
            if self._open.is_set():
                break
            self._slots.release()
            await self._open.wait()
        self._in_flight += 1
        self._idle.clear()
        try:
            self._record_start()
            yield
        finally:
            self._slots.release()
            self._in_flight -= 1
            if self._in_flight == 0:
                self._idle.set()

    @contextlib.asynccontextmanager
    async def quiesce(self) -> AsyncGenerator[None]:
        self._quiescing += 1
        self._open.clear()
        try:
            await self._idle.wait()
            yield
        finally:
            self._quiescing -= 1
            if self._quiescing == 0:
                self._open.set()

    def _record_start(self) -> None:
        now = self._clock()
        self._starts.append(now)
        while self._starts and now - self._starts[0] > START_RATE_WINDOW_S:
            self._starts.popleft()
        recent = (
            self._warned_at is not None and now - self._warned_at <= START_RATE_WINDOW_S
        )
        if not recent and starts_exceed(
            self._starts, now, window_s=START_RATE_WINDOW_S
        ):
            self._warned_at = now
            log.warning(
                "direct.start_rate_high",
                count=len(self._starts),
                window_s=START_RATE_WINDOW_S,
            )
