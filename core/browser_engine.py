"""浏览器引擎解析与有界关闭辅助（支持 Playwright 与可选的 Patchright）。"""

import asyncio
import contextlib
import importlib
from collections.abc import Callable, Coroutine
from typing import Any, cast

from .config import (
    BrowserEngine,
    get_settings,
)
from .errors import ConfigurationError
from .observability import get_logger

logger = get_logger(__name__)

_PATCHRIGHT_PIP_HINT = (
    "NAGARE_BROWSER_ENGINE=patchright but the 'patchright' package is not "
    "installed. Install it with `pip install patchright` (or `uv pip install patchright`). "
    "When using system Chrome (channel=chrome, the Nagare default) you do NOT need "
    "`patchright install chromium`. Or unset NAGARE_BROWSER_ENGINE to use the default "
    "playwright engine."
)


# 持久化 context 优雅关闭宽限：避免二次 close 强杀损坏 cookie profile
_CONTEXT_CLOSE_TIMEOUT_S = 30.0
_FORCE_CLOSE_TIMEOUT_S = 5.0
DRIVER_STOP_TIMEOUT_S = 10.0
# 外层 wait_for 兜底超时（含优雅关闭与强关）
CONTEXT_TEARDOWN_TIMEOUT_S = _CONTEXT_CLOSE_TIMEOUT_S + _FORCE_CLOSE_TIMEOUT_S + 5.0


async def run_teardown_step(
    coro: Coroutine[Any, Any, Any],
    *,
    timeout: float,  # NOSONAR S7483 - bounded-teardown helper; timeout is its contract
    owner: str,
    step: str,
) -> BaseException | None:
    """有界执行单步浏览器 teardown 并屏蔽外层取消；被取消时返回 CancelledError，否则返回 None。"""
    inner = asyncio.ensure_future(asyncio.wait_for(coro, timeout=timeout))
    try:
        await asyncio.shield(inner)
    except asyncio.CancelledError as exc:  # NOSONAR S7497
        # 取消 detached 任务以防阻塞后续租约释放
        inner.cancel()
        with contextlib.suppress(BaseException):
            await inner
        return exc
    except Exception:
        logger.warning(
            "browser_teardown.step_failed", owner=owner, step=step, exc_info=True
        )
    return None


async def _force_close_browser(context: Any, *, owner: str) -> None:
    """有界强关 ``context.browser``，不向上抛 Exception。"""
    try:
        browser = context.browser
        if browser is not None:
            await asyncio.wait_for(browser.close(), timeout=_FORCE_CLOSE_TIMEOUT_S)
            logger.warning(
                "browser_teardown.force_close_returned",
                owner=owner,
                note=(
                    "graceful context close failed; browser.close() returned "
                    "(the browser may also simply have been gone already)"
                ),
            )
    except Exception:
        # persistent context 未暴露 Chrome PID 供进程树强杀
        logger.warning(
            "browser_teardown.force_close_failed",
            owner=owner,
            remediation=(
                "a browser may still hold this profile dir — close Chrome "
                "windows using it, or kill the Chrome processes (chrome.exe "
                "on Windows) whose command line names the profile dir"
            ),
            exc_info=True,
        )


async def close_context_bounded(context: Any, *, owner: str) -> bool:
    """有界关闭持久化 BrowserContext，失败时强关；仅优雅关闭成功返回 True。"""
    try:
        await asyncio.wait_for(context.close(), timeout=_CONTEXT_CLOSE_TIMEOUT_S)
    except BaseException as exc:
        logger.warning(
            "browser_teardown.context_close_error", owner=owner, exc_info=True
        )
        await _force_close_browser(context, owner=owner)
        if not isinstance(exc, Exception):
            raise
        return False
    return True


def active_engine() -> BrowserEngine:
    return get_settings().browser_engine


def resolve_async_playwright(engine: BrowserEngine | str) -> Callable[[], Any]:
    """返回指定引擎的 ``async_playwright`` 工厂；缺少 patchright 时抛出 ConfigurationError。"""
    if engine == BrowserEngine.PATCHRIGHT:
        try:
            mod = importlib.import_module("patchright.async_api")
        except ImportError as exc:
            raise ConfigurationError(
                detail="the 'patchright' package is not installed",
                remediation_hint=_PATCHRIGHT_PIP_HINT,
            ) from exc
        return cast("Callable[[], Any]", mod.async_playwright)
    from playwright.async_api import async_playwright

    return async_playwright


def mint_evaluate_kwargs(engine: BrowserEngine | str | None = None) -> dict[str, Any]:
    """Patchright 默认在隔离上下文执行，需强制主世界以访问页面 ``grecaptcha``。"""
    eng = engine if engine is not None else active_engine()
    if eng == BrowserEngine.PATCHRIGHT:
        return {"isolated_context": False}
    return {}


def retryable_engine_errors() -> tuple[type[BaseException], ...]:
    """合并已安装引擎的传输层可重试异常类（Playwright 与 Patchright 异常类相互独立）。"""
    from playwright.async_api import Error as PwError
    from playwright.async_api import TimeoutError as PwTimeout

    errs: list[type[BaseException]] = [PwError, PwTimeout]
    try:
        mod = importlib.import_module("patchright.async_api")
    except ImportError:
        return tuple(errs)
    errs.append(cast("type[BaseException]", mod.Error))
    errs.append(cast("type[BaseException]", mod.TimeoutError))
    return tuple(errs)


def log_engine_selected(engine: BrowserEngine | str) -> None:
    logger.info("browser.engine_selected", engine=str(engine))
