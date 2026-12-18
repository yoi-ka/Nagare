"""FlowApiClient — async context-managed client for Flow's browser and HTTP transports."""

import asyncio
import contextlib
import os
import sys
from typing import Any, Self

from playwright.async_api import BrowserContext, Page, async_playwright

from auth import (
    ProfileLease,
    browser_proxy_kwargs,
    disable_features_args,
    ensure_profile_engine_compatible,
    profile_in_use_error,
    window_position_args,
)
from core import (
    CONTEXT_TEARDOWN_TIMEOUT_S,
    DRIVER_STOP_TIMEOUT_S,
    BrowserEngine,
    ConfigurationError,
    FlowApiError,
    ProfileLockedError,
    active_engine,
    close_context_bounded,
    get_logger,
    log_engine_selected,
    resolve_async_playwright,
    run_teardown_step,
)

from ..http import BrowserVisibility
from ..schemas import (
    FlowTransportStrategy,
    SupportsQuiesce,
    SupportsTransportSetup,
    TransportSetup,
)
from ._bootstrap import AccountBootstrap
from ._characters import CharacterSurface
from ._session import (
    JsonObject,
    RelaunchFailed,
    is_target_closed,
)
from .transport_factory import make_transport


def _on_linux() -> bool:
    return sys.platform.startswith("linux")


def _check_display_server(visibility: BrowserVisibility) -> None:
    """Refuse a headed launch on Linux if no display server is available."""
    if visibility == BrowserVisibility.HEADED and _on_linux():
        if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
            raise ConfigurationError(
                "A headed browser cannot start: no display server (DISPLAY is unset).",
                remediation_hint=(
                    "A headed browser launch requires a display server on Linux, but neither "
                    "DISPLAY nor WAYLAND_DISPLAY is set. Run under xvfb-run (e.g. "
                    "'xvfb-run -a nagare ...') or use --browser-visibility headless."
                ),
            )


def _is_profile_access_denied(exc: BaseException) -> bool:
    """Return True when Chrome ProcessSingleton failed with Win32 ERROR_ACCESS_DENIED (0x5)."""
    message = str(exc)
    return "ProcessSingleton" in message and (
        "(0x5)" in message or "Error code: 5" in message
    )


__all__ = ["FlowApiClient", "FlowApiError", "RelaunchFailed"]

logger = get_logger(__name__)


class FlowApiClient(CharacterSurface, AccountBootstrap):
    """Async context-managed client owning the browser context and transport lifecycle."""

    async def __aenter__(self) -> Self:
        _check_display_server(self.visibility)
        # 先启动浏览器拿到 page 再初始化 transport，避免同 profile 锁冲突
        engine = active_engine()
        log_engine_selected(engine)
        if engine == BrowserEngine.PATCHRIGHT:
            self._pw = await resolve_async_playwright(engine)().start()
        else:
            self._pw = await async_playwright().start()
        # 启动失败时回收已开启资源，防止泄露进程锁住 profile
        try:
            await self._enter_setup()
        except BaseException:
            await self._close_browser_resources(release_lease=True)
            raise
        return self

    def _persistent_context_kwargs(self) -> JsonObject:
        """Build keyword arguments for ``launch_persistent_context``."""
        profile_name = (
            self.profile_dir.name.removeprefix("profile_")
            if self.profile_dir.name.startswith("profile_")
            else None
        )
        kwargs: JsonObject = {
            "user_data_dir": str(self.profile_dir),
            "headless": self.headless,
            "viewport": {"width": 1280, "height": 720},
            "locale": "en-US",
            "extra_http_headers": {"Accept-Language": "en-US,en;q=0.9"},
            "ignore_default_args": [
                "--enable-automation",
                "--no-sandbox",
            ],
            # 显式使用 basic 存储，与登录/校验时的 cookie 加密方式保持一致
            "args": [
                "--password-store=basic",
                "--disable-blink-features=AutomationControlled",
                "--disable-dev-shm-usage",
                *window_position_args(self.settings.browser_window_position),
                *disable_features_args(),
            ],
            **browser_proxy_kwargs(self.settings.proxy_for(profile_name)),
        }
        if self.settings.browser_channel:
            kwargs["channel"] = self.settings.browser_channel
        if self.settings.har_path is not None:
            self.settings.har_path.parent.mkdir(parents=True, exist_ok=True)
            kwargs["record_har_path"] = str(self.settings.har_path)
            logger.warning(
                "client.har_capture_enabled",
                har_path=str(self.settings.har_path),
                hint="HAR file will contain full request/response bodies, headers, "
                "and cookies — do not share it publicly or attach it to a public "
                "bug report.",
            )
        return kwargs

    def _log_and_guard_launch(self, kwargs: dict[str, Any]) -> None:
        """Log browser launch metadata and guard against profile engine downgrade."""
        from core import get_cookies_path

        cookies_db = None
        try:
            cookies_db = get_cookies_path(self.profile_dir)
        except FileNotFoundError:
            pass
        launch_args: list[str] = kwargs.get("args") or []
        proxy_spec: dict[str, str] = kwargs.get("proxy") or {}
        logger.info(
            "client.persistent_context_launch",
            user_data_dir=str(self.profile_dir),
            cookies_db_present=cookies_db is not None,
            cookies_db_path=str(cookies_db) if cookies_db else None,
            platform=sys.platform,
            launch_args=launch_args,
            ignore_default_args=kwargs.get("ignore_default_args"),
            password_store_basic="--password-store=basic" in launch_args,
            proxy=proxy_spec.get("server"),
            channel=kwargs.get("channel"),
        )
        ensure_profile_engine_compatible(self.profile_dir)

    async def _acquire_lease(self) -> None:
        if self._lease is None:
            self._lease = await ProfileLease(self.profile_dir).aacquire()

    async def _enter_setup(self) -> None:
        """Initialize CDP or persistent context, page pool, locale, and transport."""
        assert self._pw is not None
        cdp_url = getattr(self.settings, "browser_cdp_url", None)
        if cdp_url:
            try:
                browser = await self._pw.chromium.connect_over_cdp(
                    cdp_url, timeout=3000
                )
                self._cdp_browser = browser
                self._using_cdp = True
                self._context = (
                    browser.contexts[0]
                    if browser.contexts
                    else await browser.new_context()
                )
                logger.info(
                    "client.cdp_connected",
                    cdp_url=cdp_url,
                    contexts=len(browser.contexts),
                )
            except Exception as exc:
                self._cdp_browser = None
                self._using_cdp = False
                raise ConfigurationError(
                    f"无法连接到浏览器 CDP ({cdp_url}): {exc}",
                    remediation_hint=f"请确认目标浏览器已启动并监听 {cdp_url}。",
                    charged="no",
                    next_action="none",
                ) from exc

        if not self._using_cdp:
            kwargs = self._persistent_context_kwargs()
            await self._acquire_lease()
            self._log_and_guard_launch(kwargs)
            self._context = await self._launch_persistent_context(kwargs)
            await self._context.add_init_script(
                "Object.defineProperty(navigator,'webdriver',{get:()=>undefined})",
            )
        else:
            await self._acquire_lease()

        n = max(1, self.settings.concurrency)
        self._pages = await self._open_page_pool(n)
        self._page_queue = asyncio.Queue[Page](maxsize=n)
        for p in self._pages:
            self._page_queue.put_nowait(p)
        self._page = self._pages[0]
        await self._bootstrap_session()
        await self._setup_transport()

    async def _launch_persistent_context(self, kwargs: JsonObject) -> BrowserContext:
        """Launch the context and classify profile access versus contention failures."""
        assert self._pw is not None
        try:
            return await self._pw.chromium.launch_persistent_context(**kwargs)
        except Exception as exc:
            # 先于 is_target_closed 判断权限拒绝，避免误报为锁冲突
            if _is_profile_access_denied(exc):
                raise ConfigurationError(
                    detail=(
                        f"Chrome cannot create runtime files under {self.profile_dir}; "
                        "the directory is not writable by this process"
                    ),
                ) from exc
            if is_target_closed(exc):
                first_line = (
                    str(exc).splitlines()[0] if str(exc) else type(exc).__name__
                )
                locked = ProfileLockedError(
                    detail=(
                        f"the browser exited immediately while launching on profile "
                        f"dir {self.profile_dir} — most likely another Chrome holds "
                        f"it (original error: {first_line})"
                    ),
                    remediation_hint=(
                        "Close Chrome windows using this profile or use a different --profile."
                    ),
                )
                raise locked from exc
            if (in_use := profile_in_use_error(exc, self.profile_dir)) is not None:
                raise in_use from exc
            raise

    async def _open_page_pool(self, n: int) -> list[Page]:
        """Open ``n`` Pages in the context, reusing the default Page as slot 0."""
        assert self._context is not None
        pages: list[Page] = []
        if self._using_cdp:
            for _ in range(n):
                page = await self._context.new_page()
                self._cdp_owned_pages.append(page)
                pages.append(page)
            return pages
        if self._context.pages:
            pages.append(self._context.pages[0])
            for _ in range(n - 1):
                pages.append(await self._context.new_page())
        else:
            for _ in range(n):
                pages.append(await self._context.new_page())
        return pages

    async def _setup_transport(self) -> None:
        """Resolve, configure, and set up ``self.transport``."""
        inp = self._transport_input
        config = self._build_transport_setup()
        if inp is None or isinstance(inp, str):
            self.transport = make_transport(inp)
            self._apply_transport_setup(self.transport, config)
            await self.transport.setup(self.profile_dir, page=self._page)
            self._owns_transport = True
        else:
            self.transport = inp
            self._owns_transport = False
            self._apply_transport_setup(self.transport, config)

    def _build_transport_setup(self) -> TransportSetup:
        return TransportSetup(
            out_dir=self._out_dir,
            output_dir=self.settings.output_dir,
        )

    def _apply_transport_setup(
        self, transport: FlowTransportStrategy, config: TransportSetup
    ) -> None:
        if isinstance(transport, SupportsTransportSetup):
            transport.apply_setup(config)

    async def __aexit__(self, *exc: object) -> None:
        try:
            if self._owns_transport and self.transport is not None:
                try:
                    await self.transport.teardown()
                except Exception:
                    logger.warning("transport_teardown_error", exc_info=True)
        finally:
            await self._close_browser_resources(release_lease=True)

    def _release_lease(self) -> None:
        if self._lease is not None:
            self._lease.release()
            self._lease = None

    async def _close_browser_resources(self, *, release_lease: bool = True) -> None:
        """Close the BrowserContext and stop Playwright with cancellation-safe teardown."""
        cancelled: BaseException | None = None
        try:
            if self._using_cdp:
                pages_to_close = list(
                    dict.fromkeys([*self._cdp_owned_pages, *self._pages])
                )

                async def _close_cdp_resources() -> None:
                    for p in pages_to_close:
                        try:
                            if not p.is_closed():
                                await p.close()
                        except Exception:  # noqa: BLE001
                            logger.warning(
                                "client.cdp_page_close_failed", exc_info=True
                            )
                    if self._cdp_browser is not None:
                        await self._cdp_browser.close()

                cancelled = (
                    await run_teardown_step(
                        _close_cdp_resources(),
                        timeout=CONTEXT_TEARDOWN_TIMEOUT_S,
                        owner="client",
                        step="cdp_disconnect",
                    )
                    or cancelled
                )
            elif self._context is not None:
                context = self._context

                async def _close_context_recording() -> None:
                    await close_context_bounded(context, owner="client")

                cancelled = (
                    await run_teardown_step(
                        _close_context_recording(),
                        timeout=CONTEXT_TEARDOWN_TIMEOUT_S,
                        owner="client",
                        step="context_close",
                    )
                    or cancelled
                )
                if self.settings.har_path is not None:
                    try:
                        self.settings.har_path.chmod(0o600)
                    except OSError:
                        logger.warning("client.har_chmod_failed", exc_info=True)
            if self._pw is not None:
                # pw.stop() 无内置超时，必须限时防止驱动卡死挂起退出
                cancelled = (
                    await run_teardown_step(
                        self._pw.stop(),
                        timeout=DRIVER_STOP_TIMEOUT_S,
                        owner="client",
                        step="driver_stop",
                    )
                    or cancelled
                )
        finally:
            self._pages = []
            self._page_queue = None
            self._page = None
            self._context = None
            self._cdp_browser = None
            self._using_cdp = False
            self._cdp_owned_pages = []
            self._pw = None
            if release_lease:
                self._release_lease()
        if cancelled is not None:
            raise cancelled

    async def relaunch(
        self, visibility: BrowserVisibility, *, unless_since: int | None = None
    ) -> None:
        """Relaunch the browser process under the held profile lease."""
        async with self._relaunch_lock:
            if self._unusable:
                raise RelaunchFailed(
                    "FlowApiClient is unusable after a failed browser relaunch"
                )
            if unless_since is not None and self.relaunch_generation != unless_since:
                logger.info(
                    "client.relaunch_skipped", generation=self.relaunch_generation
                )
                return
            if self._lease is None:
                raise RuntimeError(
                    "FlowApiClient.relaunch() requires an active entered client holding a lease"
                )
            if not self._owns_transport:
                raise ConfigurationError(
                    "FlowApiClient cannot relaunch with a caller-owned transport: it was set "
                    "up on the current browser page and would be left on a closed context. "
                    "Pass a transport name instead of an instance.",
                )
            _check_display_server(visibility)
            quiesce = (
                self.transport.quiesce()
                if isinstance(self.transport, SupportsQuiesce)
                else contextlib.nullcontext()
            )
            # 锁顺序：先 quiesce 再持旧 transport 的页面锁
            page_lock = getattr(self.transport, "_generate_lock", None)
            if not isinstance(page_lock, asyncio.Lock):
                page_lock = contextlib.nullcontext()
            self._relaunch_gate.clear()
            try:
                async with quiesce, page_lock:
                    await self._drain_and_relaunch(visibility)
                    self.relaunch_generation += 1
            finally:
                self._relaunch_gate.set()

    async def _drain_page_pool(self) -> None:
        if self._page_queue is None:
            return
        for _ in self._pages:
            await self._page_queue.get()

    async def _drain_and_relaunch(self, visibility: BrowserVisibility) -> None:
        try:
            await self._drain_page_pool()
            if self.transport is not None:
                try:
                    await self.transport.teardown()
                except Exception:
                    logger.warning("transport_teardown_error", exc_info=True)
            await self._close_browser_resources(release_lease=False)
            self.visibility = visibility
            self.headless = visibility == BrowserVisibility.HEADLESS
            engine = active_engine()
            log_engine_selected(engine)
            if engine == BrowserEngine.PATCHRIGHT:
                self._pw = await resolve_async_playwright(engine)().start()
            else:
                self._pw = await async_playwright().start()
            await self._enter_setup()
        except Exception as exc:
            self._unusable = True
            await self._close_after_failed_relaunch()
            raise RelaunchFailed(f"Browser relaunch failed: {exc}") from exc
        except asyncio.CancelledError, KeyboardInterrupt:
            self._unusable = True
            await self._close_after_failed_relaunch()
            raise

    async def _close_after_failed_relaunch(self) -> None:
        try:
            await self._close_browser_resources(release_lease=False)
        except Exception, asyncio.CancelledError:
            logger.warning("client.relaunch_cleanup_error", exc_info=True)

    async def set_archived_media(
        self, media_id: str, project_id: str, *, archived: bool
    ) -> dict[str, Any]:
        """Move or restore a media item in Flow's Trash via ``pGCYOe``."""
        from ..http import page_set_archived  # noqa: PLC0415

        page = await self._checkout_page()
        try:
            return await page_set_archived(
                page, media_id, project_id, archived=archived
            )
        finally:
            self._checkin_page(page)

    async def trash_media(self, media_id: str, project_id: str) -> dict[str, Any]:
        """Move a media item to Flow's restorable Trash via pGCYOe."""
        return await self.set_archived_media(media_id, project_id, archived=True)

    async def restore_media(self, media_id: str, project_id: str) -> dict[str, Any]:
        """Restore a media item from Flow's Trash via pGCYOe."""
        return await self.set_archived_media(media_id, project_id, archived=False)
