import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from core import ProfileEngineDowngradeError, ProfileLockedError, get_logger

from .browser_manager import context_http_get, open_headless_context
from .profile_store import require_in_home

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext

logger = get_logger(__name__)

_FLOW_URL = "https://flow.google.com/"
_MYACCOUNT_ORIGIN = "https://myaccount.google.com"
_MYACCOUNT_URL = f"{_MYACCOUNT_ORIGIN}/?hl=en"
_PROBE_TIMEOUT_MS = 30_000
_NAVIGATION_TIMEOUT_MS = 60_000
_SETTLE_TIMEOUT_MS = 15_000

_DOMAIN_RE = re.compile(r"@[\w.-]+\.[A-Za-z]{2,}")
_LOCAL_PART_PUNCT = "_.+-"
_MAX_LOCAL_PART = 64
_WORKSPACE_READY_SELECTOR = (
    "flow-home-page flow-base-prompt-box, "
    "flow-projects-grid button:has(mat-icon:text-is('add')), "
    "flow-projects-page button:has(mat-icon:text-is('add'))"
)


class FlowSessionOutcome(StrEnum):
    AUTHENTICATED = "authenticated"
    GOOGLE_SESSION_ONLY = "google_session_only"
    NO_SESSION = "no_session"
    VERIFICATION_ERROR = "verification_error"
    PROFILE_UNAVAILABLE = "profile_unavailable"


_DETAIL_BY_OUTCOME: dict[FlowSessionOutcome, str] = {
    FlowSessionOutcome.AUTHENTICATED: "Flow app session verified.",
    FlowSessionOutcome.GOOGLE_SESSION_ONLY: "Signed in to Google, but not to the Flow app.",
    FlowSessionOutcome.NO_SESSION: "No sign-in detected.",
    FlowSessionOutcome.VERIFICATION_ERROR: "Could not verify the Flow session.",
    FlowSessionOutcome.PROFILE_UNAVAILABLE: (
        "The headless Chrome read of this profile's cookies could not run."
    ),
}

_ABOUT_VERDICTS = (
    FlowSessionOutcome.AUTHENTICATED,
    FlowSessionOutcome.GOOGLE_SESSION_ONLY,
)


@dataclass(frozen=True)
class FlowSessionStatus:
    outcome: FlowSessionOutcome
    user_email: str | None
    source: str
    cause: str | None = None

    @property
    def detail(self) -> str:
        base = _DETAIL_BY_OUTCOME[self.outcome]
        return f"{base[:-1]} ({self.cause})." if self.cause else base

    @property
    def authenticated(self) -> bool:
        return self.outcome is FlowSessionOutcome.AUTHENTICATED


@dataclass(frozen=True)
class RenewResult:
    verdict: FlowSessionStatus
    landing: str | None

    @property
    def result(self) -> str:
        outcome = self.verdict.outcome
        if self.landing == "public" and outcome in _ABOUT_VERDICTS:
            return "public_landing"
        return outcome.value

    @property
    def renewed(self) -> bool:
        return self.result == FlowSessionOutcome.AUTHENTICATED.value


def _find_emails(body: str) -> list[str]:
    found: list[str] = []
    consumed = 0
    for match in _DOMAIN_RE.finditer(body):
        at = match.start()
        floor = max(consumed, at - _MAX_LOCAL_PART)
        start = at
        while start > floor and (
            body[start - 1].isalnum() or body[start - 1] in _LOCAL_PART_PUNCT
        ):
            start -= 1
        if start < at:
            found.append(body[start:at] + match.group())
            consumed = match.end()
    return found


def has_flow_session_cookies(cookies: Iterable[Mapping[str, Any]]) -> bool:
    names = {(c.get("name"), c.get("domain", "")) for c in cookies}
    has_sso = any(n == "SAPISID" and "google.com" in d for n, d in names)
    has_flow_osid = any(
        n in ("__Secure-OSID", "OSID") and "flow.google.com" in d for n, d in names
    )
    return has_sso and has_flow_osid


def _origin_of(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}" if parts.scheme else "(unparseable)"


async def _verify_flow_workspace(
    ctx: BrowserContext, source: str
) -> FlowSessionStatus | None:
    await ctx.add_init_script(
        "Object.defineProperty(navigator,'webdriver',{get:()=>undefined})",
    )
    page = await ctx.new_page()
    try:
        resp = await page.goto(
            _FLOW_URL, wait_until="domcontentloaded", timeout=_PROBE_TIMEOUT_MS
        )
        if resp is None or resp.status != 200:
            return None
        await page.locator(_WORKSPACE_READY_SELECTOR).first.wait_for(
            state="visible", timeout=_PROBE_TIMEOUT_MS
        )
        landed = urlsplit(page.url)
        if (landed.scheme, landed.netloc, landed.path) != (
            "https",
            "flow.google.com",
            "/",
        ):
            return None
        if not await page.locator(_WORKSPACE_READY_SELECTOR).first.is_visible():
            return None
        account = page.locator('a[href*="SignOutOptions"]').first
        label = (
            await account.get_attribute("aria-label") if await account.count() else ""
        )
        found = _find_emails(label or "")
        logger.info("auth_flow_workspace_verified", source=source)
        return FlowSessionStatus(
            outcome=FlowSessionOutcome.AUTHENTICATED,
            user_email=found[0] if len(set(found)) == 1 else None,
            source=source,
        )
    except Exception as exc:
        logger.warning(
            "auth_flow_workspace_probe_error", source=source, error=type(exc).__name__
        )
        return None


async def verify_flow_profile(
    profile_dir: Path,
    *,
    source: str = "verify",
) -> FlowSessionStatus:
    """在无头浏览器中检查 profile 的 Flow 登录态并提取关联邮箱。"""
    require_in_home(profile_dir, must_exist=True)

    from playwright.async_api import Error as PlaywrightError

    try:
        async with open_headless_context(profile_dir) as ctx:
            cookies = await ctx.cookies()
            has_sso = any(
                c.get("name") == "SAPISID" and "google.com" in c.get("domain", "")
                for c in cookies
            )
            if not has_sso:
                return FlowSessionStatus(FlowSessionOutcome.NO_SESSION, None, source)
            if not has_flow_session_cookies(cookies):
                return FlowSessionStatus(
                    FlowSessionOutcome.GOOGLE_SESSION_ONLY, None, source
                )
            try:
                resp = await context_http_get(
                    ctx,
                    _MYACCOUNT_URL,
                    timeout_s=_PROBE_TIMEOUT_MS / 1000,
                    max_redirects=5,
                    cookies=cookies,
                )
                page_body = await resp.text()
                final_url = str(resp.url)
            except Exception as exc:
                logger.warning(
                    "auth_myaccount_probe_unavailable",
                    source=source,
                    error=type(exc).__name__,
                )
                workspace_status = await _verify_flow_workspace(ctx, source)
                if workspace_status is not None:
                    return workspace_status
                return FlowSessionStatus(
                    FlowSessionOutcome.VERIFICATION_ERROR, None, source
                )
            if not final_url.startswith(_MYACCOUNT_ORIGIN):
                logger.info(
                    "auth_myaccount_redirected_probing_workspace",
                    source=source,
                    landed=_origin_of(final_url),
                )
                workspace_status = await _verify_flow_workspace(ctx, source)
                if workspace_status is not None:
                    return workspace_status
                logger.warning(
                    "auth_session_not_signed_in",
                    source=source,
                    landed=_origin_of(final_url),
                )
                return FlowSessionStatus(FlowSessionOutcome.NO_SESSION, None, source)
    except ProfileLockedError:
        raise
    except (PlaywrightError, ProfileEngineDowngradeError) as exc:
        logger.warning(
            "auth_profile_unavailable", source=source, error=type(exc).__name__
        )
        return FlowSessionStatus(
            outcome=FlowSessionOutcome.PROFILE_UNAVAILABLE,
            user_email=None,
            source=source,
            cause=type(exc).__name__,
        )
    except Exception as exc:
        logger.warning(
            "auth_flow_session_probe_error", source=source, error=type(exc).__name__
        )
        return FlowSessionStatus(
            outcome=FlowSessionOutcome.VERIFICATION_ERROR,
            user_email=None,
            source=source,
        )

    found = _find_emails(page_body)
    email = Counter(found).most_common(1)[0][0] if found else None
    return FlowSessionStatus(
        outcome=FlowSessionOutcome.AUTHENTICATED,
        user_email=email,
        source=source,
    )


async def renew_profile(profile_dir: Path, *, source: str = "renew") -> RenewResult:
    """无头访问 Flow 以触发 cookie 轮转，随后验证登录态。"""
    require_in_home(profile_dir, must_exist=True)

    from playwright.async_api import Error as PlaywrightError

    from flow.browser import flow_landing_kind

    landing: str | None = None
    async with open_headless_context(profile_dir) as ctx:
        await ctx.add_init_script(
            "Object.defineProperty(navigator,'webdriver',{get:()=>undefined})",
        )
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        try:
            await page.goto(
                _FLOW_URL, wait_until="domcontentloaded", timeout=_NAVIGATION_TIMEOUT_MS
            )
            try:
                await page.wait_for_load_state(
                    "networkidle", timeout=_SETTLE_TIMEOUT_MS
                )
            except PlaywrightError:
                pass
            landing = flow_landing_kind(page.url)
            logger.info("auth_renew_landed", source=source, landing=landing)
        except PlaywrightError as exc:
            logger.warning(
                "auth_renew_navigation_error", source=source, error=type(exc).__name__
            )

    verdict = await verify_flow_profile(profile_dir, source=source)
    return RenewResult(verdict=verdict, landing=landing)
