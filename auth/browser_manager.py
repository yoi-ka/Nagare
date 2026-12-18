import asyncio
import importlib
import json
import re
from collections.abc import AsyncGenerator, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from core import (
    BrowserEngine,
    ProfileEngineDowngradeError,
    ProfileLockedError,
    get_logger,
    get_settings,
)

from .profile_lease import ProfileLease

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext

log = get_logger(__name__)


def window_position_args(position: str) -> list[str]:

    return [f"--window-position={position}"] if position else []


_EXTRA_DISABLED_FEATURES = ("CloudSyncedFolderChecker",)


_PW_LIST_RE = re.compile(
    r"disabledFeatures = \[(?P<body>[^\]]*)\]\.filter\("
    r'(?P<filter>Boolean|\((?P<arg>\w+)\) => (?P=arg)(?: && (?P=arg) !== "[^"]+")*)\)'
)
_PW_SWITCH_USE = '"--disable-features=" + disabledFeatures.join(",")'


_DISABLE_FEATURES_CACHE: dict[Path, tuple[str, ...]] = {}


def _engine_package_dir(engine: BrowserEngine | None = None) -> Path:
    engine = engine or get_settings().browser_engine
    name = "patchright" if engine == BrowserEngine.PATCHRIGHT else "playwright"
    return Path(str(importlib.import_module(name).__file__)).parent


def disable_features_args(engine: BrowserEngine | None = None) -> tuple[str, ...]:

    try:
        bundle = (
            _engine_package_dir(engine) / "driver" / "package" / "lib" / "coreBundle.js"
        )
    except ImportError:
        return ()
    if (cached := _DISABLE_FEATURES_CACHE.get(bundle)) is not None:
        return cached
    try:
        js = bundle.read_text(encoding="utf-8")
    except OSError, ValueError:
        js = ""
    match = _PW_LIST_RE.search(js)
    body = re.sub(r"//[^\n]*", "", match["body"]) if match else ""
    listed = re.findall(r'"([^"]+)"', body)

    if (
        match is None
        or not listed
        or _PW_SWITCH_USE not in js
        or re.sub(r'"[^"]*"|[\s,]', "", body)
    ):
        log.warning("browser_manager.playwright_disabled_features_unreadable")
        return ()
    excluded = set(re.findall(r'!== "([^"]+)"', match["filter"]))
    features = [f for f in listed if f not in excluded]
    result = ("--disable-features=" + ",".join([*features, *_EXTRA_DISABLED_FEATURES]),)
    _DISABLE_FEATURES_CACHE[bundle] = result
    return result


_PROFILE_IN_USE_MARKER = "profile is already in use by another instance"


def profile_in_use_error(
    exc: BaseException, profile_dir: Path
) -> ProfileLockedError | None:

    msg = str(exc)

    if _PROFILE_IN_USE_MARKER not in msg or "Lock file can not be created" in msg:
        return None
    return ProfileLockedError(
        detail=f"Profile dir {profile_dir} is already in use by another browser window.",
        remediation_hint=(
            "Close the browser window using this profile and retry, or use a different --profile."
        ),
    )


def browser_proxy_kwargs(proxy: str | None) -> dict[str, Any]:

    return {"proxy": {"server": proxy}} if proxy else {}


@dataclass(frozen=True)
class ContextHttpResponse:
    status: int
    url: str
    headers: Mapping[str, str]
    content: bytes
    text_content: str

    async def body(self) -> bytes:
        return self.content

    async def text(self) -> str:
        return self.text_content


async def context_http_get(
    ctx: Any,
    url: str,
    *,
    timeout_s: float = 120.0,
    max_redirects: int = 2,
    max_retries: int = 0,
    cookies: Iterable[Mapping[str, Any]] | None = None,
    proxy: str | None = None,
) -> ContextHttpResponse:
    """使用 httpx 复用浏览器 cookies 与系统/配置代理发起 GET 请求。"""
    raw_cookies = await ctx.cookies() if cookies is None else cookies
    jar = httpx.Cookies()
    for cookie in raw_cookies:
        name, value = cookie.get("name"), cookie.get("value")
        if name is not None and value is not None:
            jar.set(
                str(name),
                str(value),
                domain=str(cookie.get("domain", "")),
                path=str(cookie.get("path", "/")),
            )

    resolved_proxy = proxy or get_settings().browser_proxy
    client_kwargs: dict[str, Any] = {
        "cookies": jar,
        "timeout": timeout_s,
        "follow_redirects": max_redirects > 0,
        "max_redirects": max(max_redirects, 0),
        "trust_env": True,
        "headers": {"Accept-Language": "en-US,en;q=0.9"},
    }
    if resolved_proxy:
        client_kwargs["proxy"] = resolved_proxy

    async with httpx.AsyncClient(**client_kwargs) as client:
        for attempt in range(max_retries + 1):
            try:
                resp = await client.get(url)
                return ContextHttpResponse(
                    status=resp.status_code,
                    url=str(resp.url),
                    headers=resp.headers,
                    content=resp.content,
                    text_content=resp.text,
                )
            except httpx.TransportError:
                if attempt >= max_retries:
                    raise
                await asyncio.sleep(0.5 * (attempt + 1))
    raise AssertionError("unreachable")


def profile_last_version(profile_dir: Path) -> str | None:

    try:
        text = (profile_dir / "Last Version").read_text(encoding="utf-8").strip()
    except OSError, UnicodeDecodeError:
        return None
    return text or None


def installed_chromium_version() -> str | None:

    try:
        registry_path = _engine_package_dir() / "driver" / "package" / "browsers.json"
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
        for browser in registry.get("browsers", []):
            if browser.get("name") == "chromium":
                version = browser.get("browserVersion")
                return str(version) if version else None
    except Exception:
        return None
    return None


def _major_version(version: str) -> int | None:
    try:
        return int(version.split(".", 1)[0])
    except ValueError:
        return None


def ensure_profile_engine_compatible(profile_dir: Path) -> None:
    if get_settings().browser_channel:
        return
    profile_version = profile_last_version(profile_dir)
    engine_version = installed_chromium_version()
    if profile_version is None or engine_version is None:
        return
    profile_major = _major_version(profile_version)
    engine_major = _major_version(engine_version)
    if profile_major is None or engine_major is None:
        return
    if engine_major >= profile_major:
        return
    log.error(
        "browser_manager.profile_engine_downgrade",
        profile_dir=str(profile_dir),
        profile_chromium=profile_version,
        engine_chromium=engine_version,
    )
    msg = (
        f"Profile {profile_dir} was written by Chromium {profile_version}, "
        f"newer than bundled {engine_version}."
    )

    raise ProfileEngineDowngradeError(msg)


@asynccontextmanager
async def open_headless_context(profile_dir: Path) -> AsyncGenerator[BrowserContext]:
    """在 ProfileLease 保护下打开无头持久化浏览器上下文，供验证和续期共用。"""
    from playwright.async_api import async_playwright

    settings = get_settings()
    profile_name = (
        profile_dir.name.removeprefix("profile_")
        if profile_dir.name.startswith("profile_")
        else None
    )
    proxy = settings.proxy_for(profile_name)
    async with ProfileLease(profile_dir):
        ensure_profile_engine_compatible(profile_dir)
        async with async_playwright() as pw:
            launch_kwargs: dict[str, Any] = {
                "user_data_dir": str(profile_dir),
                "headless": True,
                "ignore_default_args": ["--enable-automation", "--no-sandbox"],
                "args": [
                    "--password-store=basic",
                    "--disable-blink-features=AutomationControlled",
                    "--disable-dev-shm-usage",
                    *disable_features_args(BrowserEngine.PLAYWRIGHT),
                ],
                **browser_proxy_kwargs(proxy),
            }
            if settings.browser_channel:
                launch_kwargs["channel"] = settings.browser_channel
            try:
                ctx = await pw.chromium.launch_persistent_context(**launch_kwargs)
            except Exception as exc:
                if (in_use := profile_in_use_error(exc, profile_dir)) is not None:
                    raise in_use from exc
                raise
            try:
                yield ctx
            finally:
                await ctx.close()
