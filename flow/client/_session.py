"""Session state and shared primitives: page pool, response errors, and retry."""

import asyncio
import json
from pathlib import Path
from typing import Any, NoReturn, cast

from playwright.async_api import BrowserContext, Page, Playwright

from auth import ProfileLease
from core import (
    AuthExpiredError,
    BrowserSessionClosedError,
    ContentPolicyError,
    NetworkError,
    RateLimitError,
    Settings,
    WafRejectionError,
    WireFormatError,
    classify_content_safety,
    get_contextvars,
    get_logger,
    redact_sensitive_text,
)

from ..http import BrowserVisibility, plan_visibility
from ..protocol import (
    MAX_ATTEMPTS,
    parse_retry_after,
    post_with_retry,
)
from ..schemas import FlowTransportStrategy

logger = get_logger(__name__)

JsonObject = dict[str, Any]

# Playwright 关闭页面/上下文时的错误标识
_TARGET_CLOSED_MARKERS = (
    "Target page, context or browser has been closed",
    "Target closed",
)


def is_target_closed(exc: BaseException) -> bool:
    """Return True if ``exc`` is or wraps Playwright's TargetClosedError."""
    name = type(exc).__name__
    if name == "TargetClosedError":
        return True
    msg = str(exc)
    return any(marker in msg for marker in _TARGET_CLOSED_MARKERS)


_APPLICATION_JSON = "application/json"


def make_instance() -> str:
    """Build the RFC 9457 ``instance`` URI from the current correlation context."""
    correlation = get_contextvars().get("correlation_id", "")
    return f"nagare:error:{correlation}"


def _build_wire_format_discovery(resp: Any, body_text: str, route: str) -> JsonObject:
    """Build the RFC 9457 ``discovery`` payload for a :class:`WireFormatError`."""
    try:
        content_type = (
            resp.headers.get("content-type", "") if hasattr(resp, "headers") else ""
        )
    except AttributeError, TypeError:
        content_type = ""
    top_keys: list[str] = []
    try:
        parsed = (
            json.loads(body_text)
            if content_type.startswith(_APPLICATION_JSON)
            else None
        )
        if isinstance(parsed, dict):
            top_keys = sorted(cast("JsonObject", parsed).keys())
    except ValueError:
        top_keys = []
    # 先脱敏再截断，避免截断破坏 JSON 导致 token 泄露
    return {
        "route_name": route,
        "http_status": resp.status,
        "content_type": content_type,
        "top_level_keys": top_keys,
        "body_prefix_redacted": _redact_for_log(body_text)[:200],
    }


def _extract_provider_error_message(body_text: str) -> str | None:
    """Extract human-readable error message from provider JSON response body if present."""
    if not body_text or not body_text.strip():
        return None
    try:
        raw: object = json.loads(body_text)
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    data = cast("JsonObject", raw)

    error_obj: object = data.get("error")
    if isinstance(error_obj, dict):
        err_dict = cast("JsonObject", error_obj)
        json_obj: object = err_dict.get("json")
        if isinstance(json_obj, dict):
            j_dict = cast("JsonObject", json_obj)
            msg: object = j_dict.get("message")
            if isinstance(msg, str) and msg.strip():
                return msg.strip()
        msg: object = err_dict.get("message")
        if isinstance(msg, str) and msg.strip():
            return msg.strip()
    elif isinstance(error_obj, str) and error_obj.strip():
        return error_obj.strip()

    msg: object = data.get("message")
    if isinstance(msg, str) and msg.strip():
        return msg.strip()

    detail: object = data.get("detail")
    if isinstance(detail, str) and detail.strip():
        return detail.strip()

    return None


def raise_for_non_retryable(resp: Any, body_text: str, *, route: str) -> None:
    """Classify a 4xx response into a typed error; returns silently on 2xx."""
    if resp.status < 400:
        return
    instance = make_instance()
    provider_msg = _extract_provider_error_message(body_text)
    sanitized_msg = redact_sensitive_text(provider_msg) if provider_msg else None

    if resp.status == 401:
        detail = sanitized_msg if sanitized_msg else f"HTTP {resp.status}"
        raise AuthExpiredError(
            detail=detail,
            status=resp.status,
            instance=instance,
            route=route,
        )
    if resp.status == 429:
        detail = sanitized_msg if sanitized_msg else f"HTTP {resp.status}"
        raise RateLimitError(
            detail=detail,
            status=resp.status,
            instance=instance,
            route=route,
        )
    if resp.status == 403:
        detail = sanitized_msg if sanitized_msg else f"HTTP {resp.status}"
        raise WafRejectionError(
            detail=detail,
            status=resp.status,
            instance=instance,
            route=route,
        )
    if resp.status == 400:
        safety_reason = classify_content_safety(body_text)
        if safety_reason is not None:
            base_detail = (
                f"HTTP 400: Flow refused the request on content-safety grounds "
                f"(reason={safety_reason})"
            )
            detail = f"{base_detail}: {sanitized_msg}" if sanitized_msg else base_detail
            raise ContentPolicyError(
                detail=detail,
                status=resp.status,
                instance=instance,
                route=route,
                remediation_hint=(
                    f"Flow rejected the request due to content-safety policy "
                    f"({safety_reason}). If using multiple human-face reference "
                    f"images, reduce to one primary face and retry; or adjust the "
                    f"prompt to be less people-dense."
                ),
            )
    if 400 <= resp.status < 500:
        detail = (
            sanitized_msg if sanitized_msg else f"HTTP {resp.status} on 4xx fallthrough"
        )
        raise WireFormatError(
            detail=detail,
            status=resp.status,
            instance=instance,
            route=route,
            discovery=_build_wire_format_discovery(resp, body_text, route),
        )


def _redact_for_log(body_str: str) -> str:
    """Replace any reCAPTCHA token in a JSON request body with ``<redacted>``."""
    try:
        parsed = json.loads(body_str)
    except ValueError:
        return "<unparseable body redacted>"

    if not isinstance(parsed, dict):
        return body_str

    parsed_dict = cast("JsonObject", parsed)
    _redact_in_client_context(parsed_dict.get("clientContext"))
    requests_list = parsed_dict.get("requests")
    if isinstance(requests_list, list):
        for item in cast("list[Any]", requests_list):
            if isinstance(item, dict):
                _redact_in_client_context(cast("JsonObject", item).get("clientContext"))

    return json.dumps(parsed_dict)


def _redact_in_client_context(client_context: Any) -> None:
    """Mutate ``client_context["recaptchaContext"]["token"]`` to ``<redacted>`` if present."""
    if not isinstance(client_context, dict):
        return
    ctx_dict = cast("JsonObject", client_context)
    recaptcha = ctx_dict.get("recaptchaContext")
    if isinstance(recaptcha, dict):
        recaptcha_dict = cast("JsonObject", recaptcha)
        if "token" in recaptcha_dict:
            recaptcha_dict["token"] = "<redacted>"  # noqa: S105


class RelaunchFailed(BrowserSessionClosedError):  # noqa: N818
    """Raised when relaunching the browser process under a held lease fails."""

    problem_type = "urn:nagare:error:relaunch-failed"
    charged = "no"
    next_action = "retry"
    title = "Browser relaunch failed"
    _default_remediation = (
        "Nothing was charged. Close other Chrome windows using this profile and run the "
        "command again."
    )


class FlowSession:
    def __init__(
        self,
        profile_dir: Path,
        *,
        visibility: BrowserVisibility | None = None,
        settings: Settings | None = None,
        transport: FlowTransportStrategy | str | None = None,
        out_dir: Path | None = None,
    ) -> None:
        self.profile_dir = profile_dir
        self._unusable: bool = False
        # 串行化 relaunch()，重启期间清空 gate 让 _checkout_page 等待新页面池
        self._relaunch_lock = asyncio.Lock()
        self._relaunch_gate = asyncio.Event()
        self._relaunch_gate.set()
        self.relaunch_generation = 0
        self._out_dir = out_dir
        self.settings = settings if settings is not None else Settings()
        self.visibility = (
            visibility
            if visibility is not None
            else plan_visibility(self.settings.browser_visibility)
        )
        self.headless = self.visibility == BrowserVisibility.HEADLESS
        self._transport_input: FlowTransportStrategy | str | None = transport
        self.transport: FlowTransportStrategy | None = None
        self._owns_transport: bool = False
        self._pw: Playwright | None = None
        self._context: BrowserContext | None = None
        self._cdp_browser: Any | None = None
        self._using_cdp: bool = False
        self._cdp_owned_pages: list[Page] = []
        self._lease: ProfileLease | None = None
        self._pages: list[Page] = []
        self._page_queue: asyncio.Queue[Page] | None = None
        self._page: Page | None = None

    async def _raise_with_incident(self, e: Exception, *, phase: str) -> NoReturn:
        del phase
        if is_target_closed(e) and getattr(e, "next_action", None) != "reconcile":
            raise BrowserSessionClosedError() from e
        raise e

    async def _checkout_page(self) -> Page:
        """Checkout a Page from the pool (FIFO); falls back to direct ``_page`` in tests."""
        if self._page_queue is None and self._page is not None:
            return self._page
        await self._relaunch_gate.wait()
        if self._unusable:
            raise RelaunchFailed(
                "FlowApiClient is unusable after a failed browser relaunch"
            )
        if self._page_queue is None:
            msg = "FlowApiClient not entered — use `async with`"
            raise RuntimeError(msg)
        return await self._page_queue.get()

    def _checkin_page(self, page: Page) -> None:
        """Return a Page to the bounded pool (no-op when queue is absent in tests)."""
        if self._page_queue is None:
            return
        self._page_queue.put_nowait(page)

    @property
    def page(self) -> Page:
        if self._page is None:
            msg = "FlowApiClient not entered — use `async with`"
            raise RuntimeError(msg)
        return self._page

    async def _run_with_retry(self, attempt: Any, *, route: str) -> Any:
        """Execute ``attempt()`` under retry policy."""
        response: Any = None
        async for retrying in post_with_retry(max_attempts=MAX_ATTEMPTS):
            with retrying:
                response = await attempt()
                if response.status == 429:
                    raise RateLimitError(
                        detail=f"HTTP {response.status}",
                        status=response.status,
                        retry_after=parse_retry_after(response),
                        route=route,
                    )
                if response.status >= 500:
                    raise NetworkError(
                        detail=f"HTTP {response.status}",
                        status=response.status,
                        route=route,
                    )
        assert response is not None
        return response

    def _write_target(self, out_path: Path) -> Path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        return out_path
