"""reCAPTCHA Enterprise token minting via Playwright ``page.evaluate``."""

from typing import Any, Protocol, cast

from core import RecaptchaError

__all__ = ["RecaptchaError", "TokenMinter", "discover_site_key"]


class _PageLike(Protocol):
    async def evaluate(self, expression: str, arg: Any = None) -> Any: ...


_DISCOVER_SITE_KEY_JS = """
() => {
    const scripts = document.querySelectorAll('script[src*="recaptcha/enterprise.js"]');
    for (const s of scripts) {
        const m = (s.getAttribute('src') || '').match(/[?&]render=([^&]+)/);
        if (m) return m[1];
    }
    return null;
}
"""

_EXECUTE_JS = """
async ([siteKey, action]) => {
    return await new Promise((resolve, reject) => {
        if (typeof grecaptcha === 'undefined' || !grecaptcha.enterprise) {
            return reject(new Error('grecaptcha.enterprise not loaded'));
        }
        grecaptcha.enterprise.ready(() => {
            grecaptcha.enterprise
                .execute(siteKey, { action })
                .then(resolve)
                .catch(reject);
        });
    });
}
"""


async def discover_site_key(page: _PageLike) -> str:
    """Discover reCAPTCHA Enterprise site key from loaded page; raises ``RecaptchaError``."""
    try:
        key = await page.evaluate(_DISCOVER_SITE_KEY_JS)
    except Exception as exc:
        msg = f"reading the reCAPTCHA site key failed: {exc}"
        raise RecaptchaError(msg, retryable=True) from exc
    if not isinstance(key, str) or not key:
        url = getattr(page, "url", None)
        on_web_page = isinstance(url, str) and url.startswith(("https://", "http://"))
        state = (
            "carries no reCAPTCHA Enterprise script yet (Flow injects it after the page loads)"
            if on_web_page
            else "is not a Flow page, so it has no reCAPTCHA Enterprise script"
        )
        msg = f"Could not discover the reCAPTCHA site key: the page the mint ran on {state}."
        raise RecaptchaError(msg, retryable=on_web_page)
    return key


class TokenMinter:
    """Mint reCAPTCHA tokens. Caches the site key for the session."""

    def __init__(
        self, page: _PageLike, *, mint_evaluate_kwargs: dict[str, Any] | None = None
    ):
        self._page = page
        self._site_key: str | None = None
        # Patchright 需传 isolated_context=False 以访问主世界 grecaptcha
        self._mint_evaluate_kwargs = mint_evaluate_kwargs or {}

    async def site_key(self) -> str:
        if self._site_key is None:
            self._site_key = await discover_site_key(self._page)
        return self._site_key

    async def mint(self, action: str) -> str:
        """Mint a single-use reCAPTCHA Enterprise token (~2 min TTL) for ``action``."""
        site_key = await self.site_key()
        try:
            # 透传 Patchright 的可选 isolated_context 参数
            evaluate = cast("Any", self._page.evaluate)
            token = await evaluate(
                _EXECUTE_JS, [site_key, action], **self._mint_evaluate_kwargs
            )
        except Exception as exc:
            msg = (
                f"reCAPTCHA evaluate failed for action={action!r}: {exc}. "
                "Likely causes: grecaptcha not loaded, page navigated away, "
                "or Playwright timeout. Try NAGARE_BROWSER_VISIBILITY=headed."
            )
            raise RecaptchaError(msg, retryable=True) from exc
        if not isinstance(token, str) or not token:
            msg = (
                f"reCAPTCHA returned an empty token for action={action!r}. "
                "Likely causes: the page navigated away before mint. "
                "Try NAGARE_BROWSER_VISIBILITY=headed."
            )
            raise RecaptchaError(msg)
        return token
