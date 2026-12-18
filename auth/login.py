import asyncio
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import click

from core import (
    AuthBrowserRejectedError,
    AuthLoginTimeoutError,
    AuthMissingError,
    BrowserEngine,
    IdentityRecheckPendingError,
    get_logger,
    get_settings,
)

from .browser_manager import (
    browser_proxy_kwargs,
    disable_features_args,
    profile_in_use_error,
)
from .profile_lease import ProfileLease
from .profile_store import require_in_home, write_account_file
from .session import (
    FlowSessionOutcome,
    has_flow_session_cookies,
    verify_flow_profile,
)

logger = get_logger(__name__)

FLOW_LOGIN_URL = "https://flow.google.com/"
_FLOW_HOST = "flow.google.com"
GOOGLE_REJECTED_BROWSER_ROUTE = "accounts.google.com/v3/signin/rejected"
_POLL_INTERVAL_SECONDS = 3
_LANDING_SETTLE_SECONDS = 3.0
_LANDING_SETTLE_STEP_SECONDS = 0.25

_UNVERIFIED_MESSAGE: dict[FlowSessionOutcome, str] = {
    FlowSessionOutcome.GOOGLE_SESSION_ONLY: (
        "Signed in to your Google account, but the Flow app sign-in wasn't completed."
    ),
    FlowSessionOutcome.NO_SESSION: "No sign-in detected.",
    FlowSessionOutcome.VERIFICATION_ERROR: (
        "Could not verify the Flow session — this is often a network problem."
    ),
    FlowSessionOutcome.PROFILE_UNAVAILABLE: "Could not read cookies from this profile locally.",
}

_UNVERIFIED_HINT: dict[FlowSessionOutcome, str] = {
    FlowSessionOutcome.GOOGLE_SESSION_ONLY: (
        "Re-sign in to Flow in Chrome and wait until the Flow editor "
        "(the prompt box / your projects) loads."
    ),
    FlowSessionOutcome.NO_SESSION: (
        "Sign in to Google and continue until the Flow editor loads."
    ),
    FlowSessionOutcome.VERIFICATION_ERROR: "Check your connection and retry.",
    FlowSessionOutcome.PROFILE_UNAVAILABLE: (
        "Close any browser using this profile and retry auth_status."
    ),
}


def _login_launch_kwargs(
    profile_dir: Path,
    headless: bool,
    *,
    proxy: str | None = None,
    channel: str | None = None,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "user_data_dir": str(profile_dir),
        "headless": headless,
        "no_viewport": True,
        "chromium_sandbox": True,
        "ignore_default_args": ["--enable-automation"],
        "args": [
            "--disable-blink-features=AutomationControlled",
            "--window-size=1920,1080",
            "--window-position=0,0",
            "--password-store=basic",
            *disable_features_args(BrowserEngine.PLAYWRIGHT),
        ],
        **browser_proxy_kwargs(proxy),
    }
    if channel:
        kwargs["channel"] = channel
    return kwargs


def _is_on_flow_host(url: object) -> bool:
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme == "https" and (parts.hostname or "").lower() == _FLOW_HOST


def _is_public_landing(url: object) -> bool:
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and (parts.hostname or "").lower() == _FLOW_HOST
        and parts.path.rstrip("/") == "/about"
    )


async def _landed_on_public_page(page: Any) -> bool:
    if not _is_on_flow_host(getattr(page, "url", "")):
        return False
    for _ in range(int(_LANDING_SETTLE_SECONDS / _LANDING_SETTLE_STEP_SECONDS)):
        if _is_public_landing(page.url):
            return True
        await asyncio.sleep(_LANDING_SETTLE_STEP_SECONDS)
    return _is_public_landing(page.url)


def _is_google_rejected_browser_page(page: object) -> bool:
    url = getattr(page, "url", "")
    return isinstance(url, str) and GOOGLE_REJECTED_BROWSER_ROUTE in url


async def _poll_session_until_authenticated(
    ctx: Any,
    page: Any,
    timeout_seconds: int,
) -> bool:
    from playwright.async_api import Error as PlaywrightError

    timeout_at = asyncio.get_running_loop().time() + timeout_seconds
    recheck_pending = False

    while asyncio.get_running_loop().time() < timeout_at:
        try:
            if page.is_closed():
                break

            if _is_google_rejected_browser_page(page):
                raise AuthBrowserRejectedError

            if not _is_on_flow_host(getattr(page, "url", "")):
                await asyncio.sleep(_POLL_INTERVAL_SECONDS)
                continue

            cookies = await ctx.cookies()
            if has_flow_session_cookies(cookies):
                if await _landed_on_public_page(page):
                    if not recheck_pending:
                        logger.warning(
                            "auth_login_identity_recheck_pending", strategy="internal"
                        )
                        click.secho(
                            "\nGoogle identity check required. "
                            "Complete the confirmation in the browser and keep the window open "
                            "until Flow loads.",
                            fg="yellow",
                            bold=True,
                        )
                    recheck_pending = True
                else:
                    logger.info(
                        "auth_login_session_detected",
                        strategy="internal",
                        probe="cookies",
                    )
                    return True
        except asyncio.CancelledError, AuthBrowserRejectedError:
            raise
        except PlaywrightError as exc:
            if page.is_closed():
                break
            logger.warning(
                "auth_flow_session_poll_error",
                strategy="internal",
                error=type(exc).__name__,
            )
        except Exception as exc:
            logger.warning(
                "auth_flow_session_poll_error",
                strategy="internal",
                error=type(exc).__name__,
            )
            break

        await asyncio.sleep(_POLL_INTERVAL_SECONDS)
    else:
        if recheck_pending:
            msg = (
                f"Google's identity check was not completed within {timeout_seconds}s."
            )
            raise IdentityRecheckPendingError(msg)
        msg = f"Flow sign-in not completed within {timeout_seconds}s."
        raise AuthLoginTimeoutError(
            msg,
            remediation_hint=(
                "Sign in again and continue until the Flow editor loads. "
                f"Set NAGARE_AUTH_LOGIN_TIMEOUT higher if needed (current: {timeout_seconds}s)."
            ),
        )

    if recheck_pending:
        logger.warning("auth_login_closed_during_identity_recheck", strategy="internal")
        msg = "Browser was closed while Google still wanted this account to confirm it's you."
        raise IdentityRecheckPendingError(msg)
    logger.info("auth_login_browser_closed_by_user", strategy="internal")
    return False


async def login_profile(profile_dir: Path, *, headless: bool = False) -> None:
    """使用 Playwright 内置 Chromium 完成 Google Flow 登录并落盘验证结果。"""
    from playwright.async_api import async_playwright

    from core import (
        CONTEXT_TEARDOWN_TIMEOUT_S,
        close_context_bounded,
        run_teardown_step,
    )

    require_in_home(profile_dir)
    settings = get_settings()
    timeout_seconds = settings.auth_login_timeout

    profile_dir.mkdir(parents=True, exist_ok=True)
    logger.info("auth_login_started", profile_dir=str(profile_dir), strategy="internal")

    profile_name = (
        profile_dir.name.removeprefix("profile_")
        if profile_dir.name.startswith("profile_")
        else None
    )
    proxy = settings.proxy_for(profile_name)

    async with ProfileLease(profile_dir), async_playwright() as pw:
        try:
            ctx = await pw.chromium.launch_persistent_context(
                **_login_launch_kwargs(
                    profile_dir,
                    headless,
                    proxy=proxy,
                    channel=settings.browser_channel,
                ),
            )
        except Exception as exc:
            if (in_use := profile_in_use_error(exc, profile_dir)) is not None:
                raise in_use from exc
            raise

        try:
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await page.goto(
                FLOW_LOGIN_URL, wait_until="domcontentloaded", timeout=60_000
            )

            if not headless:
                click.echo(
                    "\n  Sign into your Google account in the open window.\n"
                    "  Once you reach the Flow editor, Nagare will automatically detect "
                    "success and exit.\n"
                )

            await _poll_session_until_authenticated(ctx, page, timeout_seconds)
            await asyncio.sleep(1)
        finally:
            cancelled = await run_teardown_step(
                close_context_bounded(ctx, owner="auth_login"),
                timeout=CONTEXT_TEARDOWN_TIMEOUT_S,
                owner="auth_login",
                step="context_close",
            )
        if cancelled is not None:
            raise cancelled

    status = await verify_flow_profile(profile_dir, source="login")
    if not status.authenticated:
        logger.warning(
            "auth_flow_session_unverified",
            strategy="login",
            outcome=status.outcome.value,
        )
        raise AuthMissingError(
            _UNVERIFIED_MESSAGE[status.outcome],
            remediation_hint=_UNVERIFIED_HINT[status.outcome],
        )
    write_account_file(profile_dir, status.user_email)
    who = f" ({status.user_email})" if status.user_email else ""
    click.secho(f"[OK] Flow session verified{who}.", fg="green")
