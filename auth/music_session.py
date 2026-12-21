"""Flow Music Supabase 会话解析、落盘与单次刷新锁。"""

import asyncio
import base64
import contextlib
import hashlib
import json
import os
import re
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx

from core import (
    AuthExpiredError,
    AuthMissingError,
    FlowApiError,
    NetworkError,
    get_settings,
    locks_dir,
)

from .profile_store import require_in_home

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

FLOW_MUSIC_SITE_URL = "https://www.flowmusic.app"
FLOW_MUSIC_API_PREFIX = "/__api"
SUPABASE_URL = "https://sb.flowmusic.app"
# flowmusic.app 前端内置的公开 Supabase anon key
SUPABASE_ANON_KEY = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6ImVkbmpjY3FjbWJ4ZWF4YmlkaW5yIiwicm9sZSI6ImFub24iLCJpYXQiOjE3NzE1NjEwNjQsImV4cCI6MjA4NzEzNzA2NH0."
    "XCXSuL7Th1xHecfRrP0vAOFmKwJxwBqVFLu06SxtVzg"
)
SESSION_COOKIE_BASE = "sb-sb-auth-token"
SESSION_FILENAME = "music_session.json"
_REFRESH_MARGIN_S = 120
_LOCK_TIMEOUT_S = 60.0
_LOCK_POLL_S = 0.05
_SAFE_NAME_RE = re.compile(r"[^\w\-]")

_ASYNC_LOCKS: dict[Path, asyncio.Lock] = {}


def _async_lock_for(path: Path) -> asyncio.Lock:
    key = path.resolve()
    lock = _ASYNC_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _ASYNC_LOCKS[key] = lock
    return lock


def _lock_file_for(profile_dir: Path) -> Path:
    canonical = profile_dir.resolve()
    digest = hashlib.sha256(
        str(canonical).encode("utf-8", "surrogateescape")
    ).hexdigest()[:16]
    safe_name = _SAFE_NAME_RE.sub("_", canonical.name) or "profile"
    return locks_dir(get_settings().home) / f"{safe_name}-{digest}-music-session.lock"


class _SessionFileLock:
    """结合进程内 asyncio.Lock 与跨进程文件锁保护单次使用 refresh_token。"""

    def __init__(self, profile_dir: Path, timeout: float = _LOCK_TIMEOUT_S) -> None:
        self._profile_dir = profile_dir
        self._lock_path = _lock_file_for(profile_dir)
        self._timeout = timeout
        self._async_lock = _async_lock_for(profile_dir)
        self._fh: Any = None

    async def __aenter__(self) -> None:
        await self._async_lock.acquire()
        try:
            self._lock_path.parent.mkdir(parents=True, exist_ok=True)
            fh = self._lock_path.open("a+b")
            deadline = time.monotonic() + self._timeout
            while True:
                if self._try_acquire(fh):
                    self._fh = fh
                    return
                if time.monotonic() >= deadline:
                    fh.close()
                    raise NetworkError("Timed out waiting for Flow Music session lock.")
                await asyncio.sleep(_LOCK_POLL_S)
        except BaseException:
            self._async_lock.release()
            raise

    async def __aexit__(self, *exc: object) -> None:
        try:
            if self._fh is not None:
                with contextlib.suppress(OSError):
                    self._release(self._fh)
                with contextlib.suppress(OSError):
                    self._fh.close()
                self._fh = None
        finally:
            self._async_lock.release()

    @staticmethod
    def _try_acquire(fh: Any) -> bool:
        try:
            if sys.platform == "win32":
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    @staticmethod
    def _release(fh: Any) -> None:
        if sys.platform == "win32":
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


@dataclass
class MusicSession:
    access_token: str
    refresh_token: str
    expires_at: int
    user: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> MusicSession:
        access = data.get("access_token")
        refresh = data.get("refresh_token")
        if (
            not isinstance(access, str)
            or not access
            or not isinstance(refresh, str)
            or not refresh
        ):
            msg = "Session data is missing access_token or refresh_token."
            raise ValueError(msg)
        expires_at = data.get("expires_at")
        if not expires_at:
            expires_at = int(time.time()) + int(data.get("expires_in") or 3600)
        raw_user = data.get("user")
        return cls(
            access_token=access,
            refresh_token=refresh,
            expires_at=int(expires_at),
            user=dict(raw_user) if isinstance(raw_user, Mapping) else {},
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_at": self.expires_at,
            "user": self.user,
        }

    @property
    def email(self) -> str | None:
        val = self.user.get("email")
        return val if isinstance(val, str) and val else None

    @property
    def user_id(self) -> str | None:
        val = self.user.get("id")
        return val if isinstance(val, str) and val else None

    def needs_refresh(self, now: float | None = None) -> bool:
        return (
            time.time() if now is None else now
        ) >= self.expires_at - _REFRESH_MARGIN_S


def join_cookie_chunks(
    cookies: Mapping[str, str], base: str = SESSION_COOKIE_BASE
) -> str | None:
    """拼接 sb-sb-auth-token 或 .0/.1 分片 Cookie。"""
    if base in cookies:
        return cookies[base]
    pattern = re.compile(rf"{re.escape(base)}\.(\d+)")
    chunks: list[tuple[int, str]] = []
    for name, val in cookies.items():
        if match := pattern.fullmatch(name):
            chunks.append((int(match.group(1)), val))
    if not chunks:
        return None
    return "".join(val for _, val in sorted(chunks))


def decode_cookie_value(value: str) -> dict[str, Any]:
    """解码 Supabase auth cookie 为会话字典（兼容 base64- 与旧版数组格式）。"""
    text = unquote(value.strip())
    if text.startswith("base64-"):
        raw = text[len("base64-") :]
        raw += "=" * (-len(raw) % 4)
        text = base64.urlsafe_b64decode(raw).decode("utf-8")
    data = json.loads(text)
    if isinstance(data, list) and len(data) >= 2:
        return {"access_token": data[0], "refresh_token": data[1]}
    if not isinstance(data, dict):
        msg = "Decoded cookie payload is not a JSON object."
        raise ValueError(msg)
    return data


class MusicSessionStore:
    """管理 <profile_dir>/music_session.json 的读写与路径边界校验。"""

    def __init__(self, profile_dir: Path) -> None:
        require_in_home(profile_dir)
        self.dir = profile_dir
        self.path = profile_dir / SESSION_FILENAME
        self.lock = _SessionFileLock(profile_dir)

    def exists(self) -> bool:
        return self.path.exists()

    def load(self) -> MusicSession:
        if not self.path.exists():
            raise AuthMissingError(
                "No saved Flow Music session for this profile.",
                remediation_hint="Run 'nagare login --music' to sign in.",
            )
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            return MusicSession.from_dict(raw)
        except (OSError, ValueError) as exc:
            raise AuthExpiredError(
                f"Saved Flow Music session is unreadable: {exc}",
                remediation_hint="Run 'nagare login --music' to sign in again.",
            ) from exc

    def save(self, session: MusicSession) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(session.to_dict(), indent=2), encoding="utf-8")
        with contextlib.suppress(OSError):
            os.chmod(tmp, 0o600)
        tmp.replace(self.path)

    def delete(self) -> bool:
        if self.path.exists():
            self.path.unlink()
            return True
        return False


async def refresh_music_session(
    refresh_token: str,
    *,
    client: httpx.AsyncClient | None = None,
    proxy: str | None = None,
) -> MusicSession:
    """向 Supabase GoTrue 刷新单次使用 refresh_token 并返回新会话。"""
    url = f"{SUPABASE_URL.rstrip('/')}/auth/v1/token"
    headers = {
        "apikey": SUPABASE_ANON_KEY,
        "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
        "Content-Type": "application/json",
    }
    own_client = client is None
    http = client or httpx.AsyncClient(timeout=30.0, proxy=proxy)
    try:
        resp = await http.post(
            url,
            params={"grant_type": "refresh_token"},
            json={"refresh_token": refresh_token},
            headers=headers,
        )
    except httpx.HTTPError as exc:
        detail = str(exc).strip()
        name = type(exc).__name__
        reason = f"{name}: {detail}" if detail else name
        raise NetworkError(
            f"Could not reach Flow Music auth server ({reason})"
        ) from exc
    finally:
        if own_client:
            await http.aclose()

    if resp.status_code >= 500:
        raise FlowApiError(
            f"Flow Music auth server error {resp.status_code}",
            status=resp.status_code,
            charged="no",
            next_action="retry",
            route="flowmusic:auth/token",
        )
    if resp.status_code != 200:
        try:
            body = resp.json()
            detail = (
                body.get("error_description") or body.get("msg") or resp.text
                if isinstance(body, dict)
                else resp.text
            )
        except ValueError:
            detail = resp.text
        raise AuthExpiredError(
            f"Flow Music token refresh rejected: {str(detail)[:300]}",
            status=resp.status_code,
            remediation_hint="Run 'nagare login --music' to sign in again.",
            route="flowmusic:auth/token",
        )
    return MusicSession.from_dict(resp.json())


class MusicTokenManager:
    """并发安全地提供有效 access_token，过期时加锁续期并写回磁盘。"""

    def __init__(
        self,
        store: MusicSessionStore,
        *,
        client: httpx.AsyncClient | None = None,
        proxy: str | None = None,
    ) -> None:
        self.store = store
        self.client = client
        self.proxy = proxy
        self._session: MusicSession | None = None

    @property
    def session(self) -> MusicSession:
        if self._session is None:
            self._session = self.store.load()
        return self._session

    async def access_token(self, *, force_refresh: bool = False) -> str:
        current = self.session
        if not force_refresh and not current.needs_refresh():
            return current.access_token
        async with self.store.lock:
            disk = self.store.load()
            if disk.refresh_token != current.refresh_token and not disk.needs_refresh():
                self._session = disk
                return disk.access_token
            fresh = await refresh_music_session(
                disk.refresh_token,
                client=self.client,
                proxy=self.proxy,
            )
            if not fresh.user:
                fresh.user = disk.user
            self.store.save(fresh)
            self._session = fresh
            return fresh.access_token
