"""Playwright/Patchright browser session lifecycle base for flow.google.com."""

import asyncio
from pathlib import Path
from typing import Any, cast

from playwright.async_api import Page, ViewportSize

from auth import (
    ProfileLease,
    browser_proxy_kwargs,
    disable_features_args,
    ensure_profile_engine_compatible,
    window_position_args,
)
from core import MediaDownloadError, get_logger, write_asset_async

from ..schemas import TransportSetup
from .helpers import FLOW_URL, recoverable_clip_hint

log = get_logger()

_VIEWPORT: dict[str, int] = {"width": 1280, "height": 800}


class BrowserSessionTransport:
    """``flow.google.com`` browser session lifecycle base."""

    name: str = "browser_session"

    def __init__(self) -> None:
        self._page: Page | None = None
        self._ctx: Any = None
        self._pw_cm: Any = None
        self._lease: ProfileLease | None = None
        self._setup_done: bool = False
        self._owns_playwright: bool = False
        self.setup_config: TransportSetup | None = None
        self._out_dir: Path | None = None
        self._output_dir: Path | None = None
        # 单页串行锁，防止并发页面操作互相干扰
        self._generate_lock: asyncio.Lock = asyncio.Lock()

    def apply_setup(self, config: TransportSetup) -> None:
        """Accept output and session wiring via SupportsTransportSetup."""
        self.setup_config = config
        if config.out_dir is not None:
            self._out_dir = config.out_dir
        self._output_dir = config.output_dir

    def _clip_dir(self, out_dir: Path | None) -> Path:
        return out_dir or self._out_dir or self._output_dir or Path("tmp")

    async def _save_clip(
        self,
        media_id: str,
        body: bytes,
        out_dir: Path | None = None,
    ) -> Path:
        """Persist a downloaded MP4 clip to local disk."""
        target = self._clip_dir(out_dir) / f"{media_id}.mp4"
        try:
            await write_asset_async(target, body)
        except Exception as exc:
            raise MediaDownloadError(
                media_id=media_id,
                detail=f"storing clip {media_id} failed ({type(exc).__name__})",
                remediation_hint=recoverable_clip_hint(media_id),
                retryable=False,
            ) from exc
        log.info(
            "browser_session.video_saved",
            path=str(target),
            bytes=len(body),
            media_id=media_id,
        )
        return target

    async def setup(self, profile_dir: Path, *, page: Page | None = None) -> None:
        """Acquire or launch a persistent browser page for ``profile_dir``."""
        if self._setup_done:
            return

        if page is not None:
            self._page = page
            self._owns_playwright = False
            self._setup_done = True
            log.info("browser_session.setup_shared_page")
            return

        from core import (
            CONTEXT_TEARDOWN_TIMEOUT_S,
            DRIVER_STOP_TIMEOUT_S,
            active_engine,
            close_context_bounded,
            get_settings,
            log_engine_selected,
            resolve_async_playwright,
            run_teardown_step,
        )

        engine = active_engine()
        log_engine_selected(engine)
        pw_factory = resolve_async_playwright(engine)

        pw_cm = pw_factory()
        pw: Any = await pw_cm.__aenter__()
        ctx = None
        try:
            import os

            self._lease = await ProfileLease(profile_dir).aacquire()
            locale_env = os.getenv("NAGARE_LOCALE", "en-US")
            settings = get_settings()
            profile_name = (
                profile_dir.name.removeprefix("profile_")
                if profile_dir.name.startswith("profile_")
                else None
            )
            ensure_profile_engine_compatible(profile_dir)
            launch_kwargs: dict[str, Any] = {
                "viewport": cast("ViewportSize", _VIEWPORT),
                "locale": locale_env,
                "args": [
                    "--disable-blink-features=AutomationControlled",
                    "--password-store=basic",
                    "--disable-dev-shm-usage",
                    *window_position_args(settings.browser_window_position),
                    *disable_features_args(),
                ],
                **browser_proxy_kwargs(settings.proxy_for(profile_name)),
            }
            if settings.browser_channel:
                launch_kwargs["channel"] = settings.browser_channel
            ctx = await pw.chromium.launch_persistent_context(
                str(profile_dir),
                headless=False,
                **launch_kwargs,
            )
            await ctx.add_init_script(
                "Object.defineProperty(navigator,'webdriver',{get:()=>undefined})",
            )
            self._pw_cm = pw_cm
            self._ctx = ctx
            launched_page = cast(
                "Page", ctx.pages[0] if ctx.pages else await ctx.new_page()
            )
            self._page = launched_page
            try:
                await launched_page.goto(
                    FLOW_URL, wait_until="networkidle", timeout=45_000
                )
            except Exception as e:
                log.warning("browser_session.flow_initial_goto_failed", error=str(e))
            self._owns_playwright = True
            self._setup_done = True
            log.info("browser_session.setup_own_context", profile_dir=str(profile_dir))
        except BaseException:
            if ctx is not None:
                await run_teardown_step(
                    close_context_bounded(ctx, owner="browser_session"),
                    timeout=CONTEXT_TEARDOWN_TIMEOUT_S,
                    owner="browser_session",
                    step="setup_context_close",
                )
            await run_teardown_step(
                pw_cm.__aexit__(None, None, None),
                timeout=DRIVER_STOP_TIMEOUT_S,
                owner="browser_session",
                step="setup_driver_exit",
            )
            if self._lease is not None:
                self._lease.release()
                self._lease = None
            raise

    async def refresh_auth(self) -> None:
        """No-op: Flow's page refreshes auth and reCAPTCHA tokens on submit."""
        await asyncio.sleep(0)
        log.debug("browser_session.refresh_auth_noop")

    async def teardown(self) -> None:
        """Close the Playwright context if owned and release any profile lease."""
        if not self._setup_done:
            return
        from core import (
            CONTEXT_TEARDOWN_TIMEOUT_S,
            DRIVER_STOP_TIMEOUT_S,
            close_context_bounded,
            run_teardown_step,
        )

        cancelled: BaseException | None = None
        try:
            if self._owns_playwright and self._pw_cm is not None:
                if self._ctx is not None:
                    cancelled = (
                        await run_teardown_step(
                            close_context_bounded(self._ctx, owner="browser_session"),
                            timeout=CONTEXT_TEARDOWN_TIMEOUT_S,
                            owner="browser_session",
                            step="context_close",
                        )
                        or cancelled
                    )
                cancelled = (
                    await run_teardown_step(
                        self._pw_cm.__aexit__(None, None, None),
                        timeout=DRIVER_STOP_TIMEOUT_S,
                        owner="browser_session",
                        step="driver_exit",
                    )
                    or cancelled
                )
        finally:
            if self._lease is not None:
                self._lease.release()
                self._lease = None
            self._pw_cm = None
            self._ctx = None
            self._page = None
            self._setup_done = False
            self._owns_playwright = False
        if cancelled is not None:
            raise cancelled
