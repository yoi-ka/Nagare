"""Flow Music HTTP 传输底座：鉴权刷新、退避重试、错误映射与安全下载。"""

import asyncio
from pathlib import Path
from typing import Any, Self
from urllib.parse import urlparse

import httpx

from auth import (
    FLOW_MUSIC_API_PREFIX,
    FLOW_MUSIC_SITE_URL,
    MusicSessionStore,
    MusicTokenManager,
)
from core import (
    AuthExpiredError,
    AuthMissingError,
    ContentPolicyError,
    FlowApiError,
    GFlowError,
    MediaDownloadError,
    NetworkError,
    RateLimitError,
    is_retryable,
)

DEFAULT_MUSIC_MODEL = "Lyria 4"

UPLOAD_AUDIO_INSTRUCTIONS = (
    "Tool indicating that the user has uploaded an audio file.\n\n"
    "NOTE: The agent does not have access to this tool directly."
)
ALLOWED_DOWNLOAD_HOSTS = ("storage.googleapis.com", "flowmusic.app", "www.flowmusic.app")


def _extract_detail(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        return (resp.text or resp.reason_phrase or "")[:300]
    if isinstance(body, dict):
        detail = body.get("detail") or body.get("error") or body.get("message") or body
        return str(detail)[:300]
    return str(body)[:300]


def _raise_for_response(resp: httpx.Response, *, route: str) -> None:
    if resp.status_code < 400:
        return
    detail = _extract_detail(resp)
    low = detail.lower()
    code = resp.status_code
    if code == 401:
        raise AuthExpiredError(
            detail,
            status=code,
            route=route,
            remediation_hint="Run 'nagare login --music' to sign in again.",
        )
    if code == 402 or "credit" in low or "insufficient" in low:
        raise FlowApiError(
            detail,
            status=code,
            route=route,
            charged="no",
            next_action="none",
            remediation_hint="Flow Music credits are exhausted; check get_credits.",
        )
    if code == 403:
        raise AuthMissingError(
            detail,
            status=code,
            route=route,
            remediation_hint="Check Flow Music access or region for this account.",
        )
    if code == 429:
        raise RateLimitError(detail, status=code, route=route)
    if code == 451 or "moderat" in low or "policy" in low or "flagged" in low:
        raise ContentPolicyError(detail, status=code, route=route, charged="no")
    if code >= 500:
        raise FlowApiError(
            f"HTTP {code}: {detail}",
            status=code,
            route=route,
            charged="maybe",
            next_action="retry",
        )
    raise FlowApiError(
        f"HTTP {code}: {detail}",
        status=code,
        route=route,
        charged="no",
        next_action="none",
    )


def _check_download_url(url: str) -> None:
    parsed = urlparse(url)
    host = parsed.hostname or ""
    if parsed.scheme != "https" or not any(
        host == allowed or host.endswith(f".{allowed}")
        for allowed in ALLOWED_DOWNLOAD_HOSTS
    ):
        raise MediaDownloadError(
            f"Refusing to download from unexpected host: {host}",
            charged="yes",
            next_action="none",
        )


class MusicHttpBase:
    """无浏览器纯异步 HTTP 客户端底座，调用 www.flowmusic.app/__api。"""

    def __init__(
        self,
        profile_dir: Path,
        *,
        proxy: str | None = None,
        timeout: float = 60.0,
        max_retries: int = 3,
        http: httpx.AsyncClient | None = None,
    ) -> None:
        self.store = MusicSessionStore(profile_dir)
        self.proxy = proxy
        self.timeout = timeout
        self.max_retries = max_retries
        self._owns_http = http is None
        self.http = http or httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=20.0),
            headers={
                "Accept": "application/json",
                "Origin": FLOW_MUSIC_SITE_URL,
                "Referer": f"{FLOW_MUSIC_SITE_URL}/",
            },
            proxy=proxy,
            follow_redirects=False,
        )
        self.tokens = MusicTokenManager(self.store, client=self.http, proxy=proxy)

    async def aclose(self) -> None:
        if self._owns_http:
            await self.http.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    def _url(self, path: str) -> str:
        return f"{FLOW_MUSIC_SITE_URL}{FLOW_MUSIC_API_PREFIX}/{path.lstrip('/')}"

    async def send(
        self, method: str, path: str, *, stream: bool = False, **kw: Any
    ) -> httpx.Response:
        refreshed = False
        attempt = 0
        route = f"flowmusic:{path.lstrip('/')}"
        base_headers = dict(kw.pop("headers", None) or {})
        while True:
            headers = {
                **base_headers,
                "Authorization": f"Bearer {await self.tokens.access_token()}",
            }
            resp: httpx.Response | None = None
            err: GFlowError | None = None
            try:
                req = self.http.build_request(
                    method, self._url(path), headers=headers, **kw
                )
                resp = await self.http.send(req, stream=stream)
            except httpx.TimeoutException as exc:
                err = NetworkError(
                    f"Timed out talking to flowmusic.app ({type(exc).__name__}).",
                    route=route,
                )
            except httpx.HTTPError as exc:
                err = NetworkError(str(exc) or type(exc).__name__, route=route)

            if resp is not None:
                if resp.status_code == 401 and not refreshed:
                    await resp.aclose()
                    refreshed = True
                    await self.tokens.access_token(force_refresh=True)
                    continue
                if resp.status_code < 400:
                    return resp
                if stream:
                    await resp.aread()
                    await resp.aclose()
                try:
                    _raise_for_response(resp, route=route)
                except GFlowError as exc:
                    err = exc
                finally:
                    if not stream:
                        await resp.aclose()

            assert err is not None
            if not is_retryable(err) or attempt >= self.max_retries:
                raise err
            delay = min(2**attempt * 2, 30)
            if resp is not None:
                retry_after = resp.headers.get("Retry-After", "")
                if retry_after.isdigit():
                    delay = min(int(retry_after), 60)
            await asyncio.sleep(delay)
            attempt += 1

    async def request(self, method: str, path: str, **kw: Any) -> Any:
        resp = await self.send(method, path, **kw)
        if not resp.content:
            return None
        ctype = resp.headers.get("content-type", "")
        return resp.json() if "json" in ctype else resp.text

    async def get(self, path: str, **params: Any) -> Any:
        cleaned = {k: v for k, v in params.items() if v is not None}
        return await self.request("GET", path, params=cleaned)

    async def post(self, path: str, body: Any = None, **kw: Any) -> Any:
        return await self.request("POST", path, json=body, **kw)

    async def download_url_to(self, url: str, dest: Path) -> Path:
        """从白名单域名流式下载音频、封面或视频，瞬时网络/5xx 错误自动退避重试并原子落盘。"""
        _check_download_url(url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(f"{dest.suffix}.part")
        attempt = 0
        while True:
            retry_err: str | None = None
            try:
                async with self.http.stream(
                    "GET",
                    url,
                    timeout=httpx.Timeout(120.0, connect=20.0),
                    follow_redirects=False,
                ) as resp:
                    if resp.status_code >= 500:
                        retry_err = f"HTTP {resp.status_code}"
                    elif resp.status_code != 200:
                        raise MediaDownloadError(
                            f"Download failed: HTTP {resp.status_code}",
                            status=resp.status_code,
                            charged="yes",
                            next_action="none",
                        )
                    else:
                        with tmp.open("wb") as fh:
                            async for chunk in resp.aiter_bytes(1 << 16):
                                fh.write(chunk)
                        tmp.replace(dest)
                        return dest
            except httpx.HTTPError as exc:
                detail = str(exc).strip()
                name = type(exc).__name__
                retry_err = f"{name}: {detail}" if detail else name
            tmp.unlink(missing_ok=True)
            if attempt >= self.max_retries:
                raise NetworkError(
                    f"Flow Music download failed ({retry_err})",
                    charged="yes",
                )
            await asyncio.sleep(min(2**attempt, 10))
            attempt += 1
