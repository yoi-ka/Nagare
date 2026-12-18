"""Account bootstrap on session entry: Google's account chooser."""

import re
from urllib.parse import urlsplit

from playwright.async_api import Page
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from auth import GOOGLE_REJECTED_BROWSER_ROUTE, read_account_file
from core import (
    ConfigurationError,
    FlowAccountChooserError,
    get_logger,
    redact_sensitive_text,
)

from ..browser import (
    FLOW_URL,
    is_flow_host,
    safe_page_url,
)
from ._session import FlowSession

logger = get_logger(__name__)


# 不可用代理的 Chromium 网络错误
_PROXY_FAILURES = (
    "net::ERR_PROXY_CONNECTION_FAILED",
    "net::ERR_TUNNEL_CONNECTION_FAILED",
)

# 点击账号选择行后等待落地的超时时间（毫秒）
_CHOOSER_LANDING_TIMEOUT_MS = 30_000


class AccountBootstrap(FlowSession):
    async def _handle_account_chooser(self, page: Page) -> bool:
        """Select the recorded Google account on accountchooser if encountered.

        Returns True if clicked, False if not on chooser; raises FlowAccountChooserError if missing.
        """
        url = getattr(page, "url", "") or ""
        # 必须精确匹配 host，避免把带 continue 参数或拒绝页误判为选择器
        if not isinstance(url, str):
            return False
        try:
            parts = urlsplit(url)
            host = (parts.hostname or "").lower()
        except ValueError:
            return False
        is_accounts_host = parts.scheme == "https" and host == "accounts.google.com"
        if not is_accounts_host or GOOGLE_REJECTED_BROWSER_ROUTE in url:
            return False

        on_chooser_path = parts.path.rstrip("/").endswith("accountchooser")
        if not on_chooser_path and await page.locator("[data-email]").count() == 0:
            return False

        email = read_account_file(self.profile_dir)
        if not email:
            raise FlowAccountChooserError(
                detail=(
                    f"Google sign-in/chooser displayed at {safe_page_url(url)} but no "
                    f"account is recorded in this profile to auto-select."
                )
            )

        # 仅精确匹配账号行，避免误点 Remove / Sign out
        row = page.locator(f'[data-email="{email}" i]')
        count = await row.count()
        if count == 0:
            row = page.get_by_text(re.compile(rf"^{re.escape(email)}$", re.IGNORECASE))
            count = await row.count()

        if count == 0:
            raise FlowAccountChooserError(
                detail=(
                    f"Account chooser displayed at {safe_page_url(url)} but recorded "
                    f"account '{email}' was not found among selectable accounts."
                )
            )

        await row.first.click()
        # wait_for_url 成功时返回 None，超时则抛 PlaywrightTimeoutError
        try:
            await page.wait_for_url(is_flow_host, timeout=_CHOOSER_LANDING_TIMEOUT_MS)
        except PlaywrightTimeoutError as exc:
            landed = page.url
            raise FlowAccountChooserError(
                detail=(
                    f"Clicked recorded account '{email}' on the chooser but the session "
                    f"did not reach Flow within 30s — it is at {safe_page_url(landed)}."
                )
            ) from exc
        logger.info(
            "client.account_chooser_autoselected",
            account=redact_sensitive_text(email),
        )
        return True

    async def _bootstrap_session(self) -> None:
        """Navigate to Flow and handle Google's account chooser if encountered."""
        assert self._page is not None
        try:
            await self._page.goto(
                FLOW_URL,
                wait_until="domcontentloaded",
                timeout=60_000,
            )
        except Exception as exc:
            code = next((c for c in _PROXY_FAILURES if c in str(exc)), None)
            if code is not None:
                raise ConfigurationError(
                    f"the browser could not reach Flow through its proxy ({code})",
                    remediation_hint=(
                        "Check that the proxy in NAGARE_BROWSER_PROXY is running and "
                        "reachable, or unset it (with it unset, the browser uses the "
                        "system proxy)."
                    ),
                ) from exc
            raise
        await self._handle_account_chooser(self._page)
