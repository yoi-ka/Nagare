"""Flow Music 一次性交互式浏览器登录。"""

import asyncio
import contextlib
import re
from pathlib import Path
from typing import Any

import click

from auth import (
    ProfileLease,
    browser_proxy_kwargs,
    disable_features_args,
    profile_in_use_error,
    require_in_home,
)
from core import (
    CONTEXT_TEARDOWN_TIMEOUT_S,
    AuthLoginTimeoutError,
    AuthMissingError,
    BrowserEngine,
    close_context_bounded,
    get_logger,
    get_settings,
    run_teardown_step,
)

from .session import (
    FLOW_MUSIC_SITE_URL,
    SESSION_COOKIE_BASE,
    MusicSession,
    MusicSessionStore,
    decode_cookie_value,
    join_cookie_chunks,
    refresh_music_session,
)

logger = get_logger(__name__)
_POLL_INTERVAL_S = 1.0


def _login_launch_kwargs(
    profile_dir: Path,
    *,
    proxy: str | None = None,
    channel: str | None = None,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "user_data_dir": str(profile_dir),
        "headless": False,
        "no_viewport": True,
        "chromium_sandbox": True,
        "ignore_default_args": ["--enable-automation"],
        "args": [
            "--disable-blink-features=AutomationControlled",
            "--password-store=basic",
            "--window-size=1200,900",
            *disable_features_args(BrowserEngine.PLAYWRIGHT),
        ],
        **browser_proxy_kwargs(proxy),
    }
    if channel:
        kwargs["channel"] = channel
    return kwargs


async def _poll_music_session(
    ctx: Any,
    page: Any,
    *,
    timeout_seconds: int,
    proxy: str | None = None,
) -> MusicSession:
    timeout_at = asyncio.get_running_loop().time() + timeout_seconds
    while asyncio.get_running_loop().time() < timeout_at:
        if not ctx.pages:
            raise AuthMissingError(
                "Browser window was closed before Flow Music sign-in completed.",
                remediation_hint="Re-run 'nagare login --music' and complete Google sign-in.",
            )
        cookies = await ctx.cookies()
        jar = {
            c["name"]: c["value"]
            for c in cookies
            if c.get("name", "").startswith(SESSION_COOKIE_BASE)
            and "flowmusic" in c.get("domain", "")
        }
        joined = join_cookie_chunks(jar)
        if joined:
            session: MusicSession | None = None
            with contextlib.suppress(ValueError):
                data = decode_cookie_value(joined)
                if data.get("access_token") and data.get("refresh_token"):
                    session = MusicSession.from_dict(data)
            if session is not None:
                try:
                    fresh = await refresh_music_session(
                        session.refresh_token, proxy=proxy
                    )
                except Exception as exc:  # noqa: BLE001
                    click.echo(
                        f"Stored browser session is invalid ({exc}); clearing cookies for fresh sign-in."
                    )
                    try:
                        await ctx.clear_cookies(domain=re.compile(r"flowmusic\.app$"))
                    except TypeError:
                        await ctx.clear_cookies()
                    await page.goto(
                        FLOW_MUSIC_SITE_URL,
                        wait_until="domcontentloaded",
                        timeout=60_000,
                    )
                else:
                    if not fresh.user:
                        fresh.user = session.user
                    return fresh
        await asyncio.sleep(_POLL_INTERVAL_S)

    raise AuthLoginTimeoutError(
        f"Flow Music sign-in not completed within {timeout_seconds}s.",
        remediation_hint=(
            "Re-run 'nagare login --music' and finish signing in on flowmusic.app. "
            f"Set NAGARE_AUTH_LOGIN_TIMEOUT higher if needed (current: {timeout_seconds}s)."
        ),
    )


async def login_music_profile(
    profile_dir: Path, *, proxy: str | None = None
) -> MusicSession:
    """打开 Chrome 完成 Flow Music 登录，立刻刷新验证后落盘 music_session.json。"""
    from playwright.async_api import async_playwright

    require_in_home(profile_dir)
    settings = get_settings()
    profile_dir.mkdir(parents=True, exist_ok=True)
    logger.info("music_login_started", profile_dir=str(profile_dir))

    async with ProfileLease(profile_dir), async_playwright() as pw:
        try:
            ctx = await pw.chromium.launch_persistent_context(
                **_login_launch_kwargs(
                    profile_dir,
                    proxy=proxy,
                    channel=settings.browser_channel,
                )
            )
        except Exception as exc:
            if (in_use := profile_in_use_error(exc, profile_dir)) is not None:
                raise in_use from exc
            raise

        try:
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await page.goto(
                FLOW_MUSIC_SITE_URL, wait_until="domcontentloaded", timeout=60_000
            )
            click.echo(
                "\n  Sign into Flow Music with Google in the open window.\n"
                "  Nagare will detect the session, verify it, and close the window automatically.\n"
            )
            fresh = await _poll_music_session(
                ctx,
                page,
                timeout_seconds=settings.auth_login_timeout,
                proxy=proxy,
            )
        finally:
            cancelled = await run_teardown_step(
                close_context_bounded(ctx, owner="music_login"),
                timeout=CONTEXT_TEARDOWN_TIMEOUT_S,
                owner="music_login",
                step="context_close",
            )
        if cancelled is not None:
            raise cancelled

    MusicSessionStore(profile_dir).save(fresh)
    who = f" ({fresh.email})" if fresh.email else ""
    click.secho(f"[OK] Flow Music session verified{who}.", fg="green")
    return fresh
