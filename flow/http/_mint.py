"""在已就绪的 flow.google.com 页面上签发 reCAPTCHA token。"""

import asyncio
import time
from collections.abc import Callable

from playwright.async_api import Page

from core import (
    RecaptchaError,
    get_logger,
    mint_evaluate_kwargs,
    redact_sensitive_text,
)

from ..browser import (
    FLOW_URL,
    classify_navigation_error,
    is_flow_host,
    raise_if_known_landing,
    safe_page_url,
)
from ..protocol import TokenMinter
from .submit_policy import (
    needs_rearm,
    not_sent,
)

log = get_logger(__name__)

_MINT_BUDGET_S = 25.0  # 新导航页面加载 reCAPTCHA 的等待上限
_MINT_RETRY_S = 0.5
_NAVIGATE_MS = 45_000
_PROJECT_PREFIX = f"{FLOW_URL}project/"


async def arm_page(page: Page, project_id: str) -> None:
    """确保 page 位于 flow.google.com 项目页；已在该域项目页时不重复导航。"""
    target_url = f"{_PROJECT_PREFIX}{project_id}"
    try:
        if not page.url.startswith(_PROJECT_PREFIX):
            await page.goto(
                target_url,
                wait_until="domcontentloaded",
                timeout=_NAVIGATE_MS,
            )
    except Exception as exc:
        detail = redact_sensitive_text((str(exc).strip().splitlines() or [""])[0])[
            :160
        ]
        log.warning(
            "direct.arm_page_failed",
            project_id=project_id,
            error_type=type(exc).__name__,
            detail=detail,
        )
        if (
            classified := classify_navigation_error(
                exc, url=target_url, timeout_s=_NAVIGATE_MS // 1000
            )
        ) is not None:
            raise not_sent(
                f"navigation_failed:{type(exc).__name__}", error=classified
            ) from exc
        reason = (
            f"navigation_failed:{type(exc).__name__}: {detail}"
            if detail
            else f"navigation_failed:{type(exc).__name__}"
        )
        raise not_sent(reason) from exc
    if not is_flow_host(page.url):
        raise not_sent("off_flow_host")


async def _mint_token_loop(page: Page, action: str) -> str:
    """在当前页面上为指定 action 签发 reCAPTCHA token，脚本未就绪时在预算内重试。"""
    minter = TokenMinter(page, mint_evaluate_kwargs=mint_evaluate_kwargs())
    deadline = time.monotonic() + _MINT_BUDGET_S
    while True:
        try:
            remaining = max(deadline - time.monotonic(), 0.1)
            token = await asyncio.wait_for(minter.mint(action), remaining)
            log.info("direct.minted", action=action)
            return token
        except TimeoutError as exc:
            raise RecaptchaError(
                f"reCAPTCHA mint timed out after {_MINT_BUDGET_S:.0f}s for action={action!r}.",
                retryable=True,
            ) from exc
        except RecaptchaError:
            if time.monotonic() >= deadline:
                raise
            await asyncio.sleep(_MINT_RETRY_S)


async def mint_page_recaptcha(page: Page, project_id: str, action: str) -> str:
    """确保 page 位于 Flow 项目页并签发 reCAPTCHA token，抛出标准 GFlowError。"""
    if not page.url.startswith(_PROJECT_PREFIX):
        target_url = f"{_PROJECT_PREFIX}{project_id}"
        try:
            await page.goto(
                target_url, wait_until="domcontentloaded", timeout=_NAVIGATE_MS
            )
        except Exception as exc:
            if (
                classified := classify_navigation_error(
                    exc, url=target_url, timeout_s=_NAVIGATE_MS // 1000
                )
            ) is not None:
                raise classified from exc
            raise
        await raise_if_known_landing(
            page, requested=target_url, at=f"rpc.mint.{action}"
        )
    return await _mint_token_loop(page, action)


async def _mint(page: Page, project_id: str, action: str) -> str:
    """在项目页上为指定 action 签发 reCAPTCHA token，失败时转为 NotSent 信号。"""
    await arm_page(page, project_id)
    try:
        return await _mint_token_loop(page, action)
    except RecaptchaError as exc:
        log.warning(
            "direct.mint_failed",
            action=action,
            url=safe_page_url(page.url),
            error_type=type(exc).__name__,
            detail=redact_sensitive_text(str(exc))[:240],
        )
        raise not_sent("mint_failure:RecaptchaError", error=exc) from exc
    except Exception as exc:
        detail = redact_sensitive_text((str(exc).strip().splitlines() or [""])[0])[
            :160
        ]
        log.warning(
            "direct.mint_failed",
            action=action,
            url=safe_page_url(page.url),
            error_type=type(exc).__name__,
            detail=detail,
        )
        reason = (
            f"mint_failure:{type(exc).__name__}: {detail}"
            if detail
            else f"mint_failure:{type(exc).__name__}"
        )
        raise not_sent(reason) from exc


class PageTokenSource:
    """管理单页 token 签发、加锁与超时/拒收后的页面重建（clock 需使用墙钟时间）。"""

    def __init__(
        self, page: Page, *, lock: asyncio.Lock, clock: Callable[[], float] = time.time
    ) -> None:
        self._page = page
        self._owned = False  # 初始页面属于池，不由本类关闭
        self._lock = lock
        self._clock = clock
        self._last_mint_wall: float | None = None
        self._discarded = False

    @property
    def page(self) -> Page:
        return self._page

    def for_project(self, project_id: str) -> ProjectTokens:
        return ProjectTokens(self, project_id)

    async def mint_on(self, project_id: str, action: str) -> tuple[Page, str]:
        async with self._lock:
            if self._discarded:
                await self._replace_page("refused")
            elif needs_rearm(
                last_mint_wall=self._last_mint_wall, now_wall=self._clock()
            ):
                await self._replace_page("wall_gap")
            page = self._page
            token = await _mint(page, project_id, action)
            self._last_mint_wall = self._clock()
            return page, token

    def discard(self, page: Page) -> None:
        if page is self._page:
            self._discarded = True

    async def _replace_page(self, reason: str) -> None:
        old, old_owned = self._page, self._owned
        try:
            self._page = await old.context.new_page()
        except Exception as exc:
            raise not_sent(f"rearm_failed:{type(exc).__name__}") from exc
        self._owned, self._discarded, self._last_mint_wall = True, False, None
        log.info("mint.rearmed", reason=reason)
        if old_owned:
            try:
                await old.close()
            except Exception as exc:
                log.warning("direct.page_close_failed", error_type=type(exc).__name__)


class ProjectTokens:
    """绑定特定 project_id 的单次尝试 token 源。"""

    def __init__(self, source: PageTokenSource, project_id: str) -> None:
        self._source = source
        self._project_id = project_id
        self._minted_on: Page | None = None

    async def mint(self, action: str) -> str:
        self._minted_on, token = await self._source.mint_on(self._project_id, action)
        return token

    def discard(self) -> None:
        if self._minted_on is not None:
            self._source.discard(self._minted_on)
