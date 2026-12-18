"""Private retry layer for FlowApiClient."""

import asyncio
import random
from collections.abc import AsyncIterator
from typing import Any, cast

from core import (
    NetworkError,
    RateLimitError,
    retryable_engine_errors,
)

MAX_ATTEMPTS = 3
RETRY_AFTER_CAP_SECONDS = 60.0


def _get_headers_dict(obj: Any) -> dict[str, str] | None:
    if obj is None:
        return None
    headers_val: Any = getattr(obj, "headers", None)
    if headers_val is None and isinstance(obj, dict):
        d_obj: dict[Any, Any] = cast("dict[Any, Any]", obj)
        headers_val = d_obj.get("headers")
        if headers_val is None:
            headers_val = d_obj
    if headers_val is None:
        return None
    if isinstance(headers_val, dict):
        d_hdr: dict[Any, Any] = cast("dict[Any, Any]", headers_val)
        return {str(k).lower(): str(v) for k, v in d_hdr.items()}
    if hasattr(headers_val, "get"):
        get_fn: Any = headers_val.get
        val: Any = get_fn("retry-after") or get_fn("Retry-After")
        if val is not None:
            return {"retry-after": str(val)}
    return None


def parse_retry_after(response: Any) -> float | None:
    """Extract the ``Retry-After`` header (seconds form only). Caps at 60s."""
    headers_dict = _get_headers_dict(response)
    if not headers_dict:
        return None
    raw = headers_dict.get("retry-after")
    if not raw:
        return None
    try:
        seconds = float(raw)
    except TypeError, ValueError:
        return None
    return min(seconds, RETRY_AFTER_CAP_SECONDS)


class _Attempt:
    """Single retry attempt context; suppresses retryable errors until the final try."""

    def __init__(
        self, retryable: tuple[type[BaseException], ...], is_last: bool
    ) -> None:
        self._retryable = retryable
        self._is_last = is_last
        self.exc: BaseException | None = None

    def __enter__(self) -> None:
        return None

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        _tb: Any,
    ) -> bool:
        if exc is None or self._is_last or not isinstance(exc, self._retryable):
            return False
        self.exc = exc
        return True


def _backoff_seconds(attempt: int, exc: BaseException) -> float:
    if isinstance(exc, RateLimitError) and exc.retry_after is not None:
        return min(exc.retry_after, RETRY_AFTER_CAP_SECONDS)
    base = 2 ** (attempt - 1)
    jitter = base * 0.25 * (2 * random.random() - 1)  # noqa: S311
    return max(0.0, base + jitter)


async def post_with_retry(
    *, _retry_on_5xx: bool = True, max_attempts: int = MAX_ATTEMPTS
) -> AsyncIterator[_Attempt]:
    """Yield attempt contexts with jittered exponential backoff and Retry-After support."""
    del _retry_on_5xx
    retryable = (NetworkError, RateLimitError, *retryable_engine_errors())
    for attempt in range(1, max_attempts + 1):
        ctx = _Attempt(retryable, is_last=attempt >= max_attempts)
        yield ctx
        if ctx.exc is None:
            return
        await asyncio.sleep(_backoff_seconds(attempt, ctx.exc))
