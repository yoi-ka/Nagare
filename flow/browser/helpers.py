"""Shared constants and helpers for Flow browser transports."""

import re
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from auth import ContextHttpResponse, context_http_get
from core import (
    AuthExpiredError,
    ConfigurationError,
    FlowAccountChooserError,
    FlowApiError,
    GFlowError,
    MediaDownloadError,
    NetworkError,
    get_logger,
    retryable_engine_errors,
)

log = get_logger(__name__)

FLOW_URL: str = "https://flow.google.com/"
_FLOW_HOST = "flow.google.com"
_PROXY_FAILURES = (
    "net::ERR_PROXY_CONNECTION_FAILED",
    "net::ERR_TUNNEL_CONNECTION_FAILED",
)
_NET_ERR_RE = re.compile(r"net::ERR_[A-Z0-9_]+")


def classify_navigation_error(
    exc: Exception, *, url: str, timeout_s: int
) -> GFlowError | None:
    """将浏览器导航异常归类为 ConfigurationError 或 NetworkError。"""
    text = str(exc)
    proxy_code = next((c for c in _PROXY_FAILURES if c in text), None)
    if proxy_code is not None:
        return ConfigurationError(
            f"the browser could not reach Flow through its proxy ({proxy_code})",
            remediation_hint=(
                "Check that the proxy in NAGARE_BROWSER_PROXY is running and "
                "reachable, or unset it (with it unset, the browser uses the "
                "system proxy)."
            ),
        )
    safe = safe_page_url(url)
    if isinstance(exc, PlaywrightTimeoutError) or type(exc).__name__ == "TimeoutError":
        return NetworkError(
            f"Timed out loading {safe} after {timeout_s}s.",
            route=safe,
            charged="no",
            remediation_hint="Check network or proxy connectivity to flow.google.com and retry.",
        )
    match = _NET_ERR_RE.search(text)
    if match is not None:
        return NetworkError(
            f"Could not reach {safe} ({match.group(0)}).",
            route=safe,
            charged="no",
            remediation_hint="Check network or proxy connectivity to flow.google.com and retry.",
        )
    return None


def is_flow_host(url: object) -> bool:
    """Return True when ``url`` is on ``https://flow.google.com``."""
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme == "https" and (parts.hostname or "").lower() == _FLOW_HOST


_FLOW_LANDING_PATHS: dict[str, str] = {
    "/about": "public",
    "/unavailable": "unavailable",
    "/unsupported-country": "unsupported_country",
    "/unsupported-browser": "unsupported_browser",
    "/age-restricted": "age_restricted",
    "/account-suspended": "account_suspended",
}

_FLOW_404_REASONS: dict[str, str] = {
    "project": "missing_project",
    "account": "missing_account",
}


def flow_landing_kind(url: object) -> str | None:
    """Identify non-app landings or return None for app routes."""
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme != "https":
        return None
    host = (parts.hostname or "").lower()
    path = parts.path.rstrip("/")

    if host == "accounts.google.com":
        # Keep bot-rejection route as None so it uses its own error.
        if path.endswith("/v3/signin/rejected"):
            return None
        return "chooser" if path.endswith("accountchooser") else "signin"

    if host != _FLOW_HOST:
        return None
    if path in _FLOW_LANDING_PATHS:
        return _FLOW_LANDING_PATHS[path]
    if path == "/404":
        reasons = parse_qs(parts.query).get("reason") or []
        return _FLOW_404_REASONS.get(reasons[0]) if len(reasons) == 1 else None
    return None


#: Account-index path segment collapsed in user-facing URLs.
_ACCOUNT_INDEX_RE = re.compile(r"/u/\d+/")


def safe_page_url(url: object) -> str:
    """Return scheme+host+path with account index collapsed to /u/N/."""
    text = str(url or "")
    try:
        parts = urlsplit(text)
    except ValueError:
        return ""
    if not parts.scheme or not parts.netloc:
        return text
    return (
        f"{parts.scheme}://{parts.netloc}{_ACCOUNT_INDEX_RE.sub('/u/N/', parts.path)}"
    )


_FLOW_LANDING_ERRORS: dict[str, tuple[str, str]] = {
    "unavailable": (
        "Flow is unavailable for this account ({safe}).",
        "Use an account with Flow access.",
    ),
    "unsupported_country": (
        "Flow is not available in this region ({safe}).",
        "Switch to a supported region or proxy and retry.",
    ),
    "unsupported_browser": (
        "Flow rejected this browser ({safe}).",
        "Update Chrome or check browser configuration and retry.",
    ),
    "age_restricted": (
        "Flow is age-restricted for this account ({safe}).",
        "Use an eligible Google account.",
    ),
    "account_suspended": (
        "Google account is suspended on Flow ({safe}).",
        "Check account status in Chrome or switch accounts.",
    ),
    "missing_account": (
        "Flow account mismatch ({safe}).",
        "Sign in to the right Google account in Chrome and retry.",
    ),
}


async def raise_if_known_landing(page: object, *, requested: str, at: str) -> None:
    """Raise a typed error when ``page`` landed on a known non-app Flow route."""
    url = str(getattr(page, "url", "") or "")
    safe = safe_page_url(url)

    kind = flow_landing_kind(url)
    if kind is None:
        return
    log.info("ui_driver.known_landing", at=at, kind=kind, url=safe, requested=requested)
    if kind == "chooser":
        raise FlowAccountChooserError(
            detail=f"Google account chooser displayed ({safe}) instead of {requested}.",
            remediation_hint="Select the target account in Chrome and retry.",
        )
    if kind == "missing_project":
        raise ConfigurationError(
            detail=f"Project not found or inaccessible ({safe}).",
            remediation_hint="Check the project UUID or omit project to create a new one.",
        )
    if kind == "signin":
        raise AuthExpiredError(
            detail=f"Session is signed out ({safe}).",
            remediation_hint="Sign in to flow.google.com in Chrome and retry.",
        )
    if kind in _FLOW_LANDING_ERRORS:
        detail_tpl, hint = _FLOW_LANDING_ERRORS[kind]
        raise FlowApiError(
            detail=detail_tpl.format(safe=safe),
            remediation_hint=hint,
            retryable=False,
            charged="no",
        )
    raise FlowApiError(
        detail=f"Flow redirected to public landing ({safe}) instead of {requested}.",
        retryable=False,
        charged="no",
        next_action="reauth",
        remediation_hint="Open flow.google.com in Chrome and finish any verification check.",
    )


_ALLOWED_DOWNLOAD_HOST_SUFFIXES: tuple[str, ...] = (
    "googleusercontent.com",
    "googleapis.com",
    "google.com",
    "flow-content.google",
)


def is_allowed_download_host(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError, TypeError:
        return False
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    return any(
        host == suffix or host.endswith("." + suffix)
        for suffix in _ALLOWED_DOWNLOAD_HOST_SUFFIXES
    )


PROJECT_URL_FRAGMENT = "/project/"


def extract_project_id(url: str) -> str | None:
    """Extract project UUID from a Flow editor URL, or None."""
    if PROJECT_URL_FRAGMENT not in url:
        return None
    try:
        return url.split(PROJECT_URL_FRAGMENT)[1].split("?", maxsplit=1)[0]
    except IndexError, ValueError:
        return None


_DOWNLOAD_ATTEMPTS = 3

_DOWNLOAD_TIMEOUT_MS = 180_000


async def get_signed_media(
    page: Any,
    url: str,
    *,
    media_id: str,
    route: str,
    max_redirects: int,
    remediation: str,
    retryable: bool | None = None,
) -> ContextHttpResponse:
    """GET a signed media URL with httpx retry on transient connection resets."""
    try:
        return await context_http_get(
            page.context,
            url,
            timeout_s=_DOWNLOAD_TIMEOUT_MS / 1000,
            max_redirects=max_redirects,
            max_retries=_DOWNLOAD_ATTEMPTS - 1,
        )
    except (httpx.HTTPError, *retryable_engine_errors()) as exc:
        log.warning(
            "media.download_transport_failed",
            media_id=media_id,
            attempts=_DOWNLOAD_ATTEMPTS,
            error_class=type(exc).__name__,
            route=route,
        )
        raise MediaDownloadError(
            media_id=media_id,
            detail=(
                f"the signed media URL for {media_id} dropped the connection on all "
                f"{_DOWNLOAD_ATTEMPTS} attempts ({type(exc).__name__})"
            ),
            remediation_hint=remediation,
            route=route,
            retryable=retryable,
        ) from exc


def recoverable_clip_hint(media_id: str) -> str:
    return f"Clip {media_id} is saved in Flow; recover with download_media(media_id='{media_id}') instead of regenerating."


def retry_the_recovery_hint(media_id: str) -> str:
    return f"Clip {media_id} is still in Flow; retry download_media (check proxy/VPN if resets persist)."
