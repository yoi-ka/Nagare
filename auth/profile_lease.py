import asyncio
import hashlib
import json
import os
import re
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import NoReturn

from core import (
    ProfileLockedError,
    SecurityError,
    get_settings,
    locks_dir,
)

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

from types import TracebackType

__all__ = ["ProfileLease"]


_PROCESS_OBSERVED_START = time.time()

_SAFE_NAME_RE = re.compile(r"[^\w\-]")


_registry: dict[Path, ProfileLease] = {}
_registry_guard = threading.Lock()


_METADATA_VERSION = 1


def _lock_filename(canonical: Path) -> str:
    digest = hashlib.sha256(
        str(canonical).encode("utf-8", "surrogateescape")
    ).hexdigest()
    safe_name = _SAFE_NAME_RE.sub("_", canonical.name) or "profile"
    return f"{safe_name}-{digest[:16]}.lock"


def _raise_locked(
    reason: str,
    canonical: Path,
    *,
    cause: BaseException | None = None,
) -> NoReturn:
    err = ProfileLockedError(
        detail=f"profile {canonical} is locked ({reason})",
        remediation_hint=(
            "Another Nagare process is holding this profile. "
            "Wait for it to finish, close it and retry, or set NAGARE_LEASE_WAIT_SECONDS."
        ),
    )
    if cause is not None:
        raise err from cause
    raise err


_WAIT_POLL_SECONDS = 0.5


def _retry_delay(deadline: float | None) -> float | None:

    if deadline is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    return min(_WAIT_POLL_SECONDS, remaining)


def _lock_nonblocking(fd: int) -> None:

    if sys.platform == "win32":
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock(fd: int) -> None:
    if sys.platform == "win32":
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)


class ProfileLease:
    def __init__(self, profile_dir: Path | str) -> None:
        settings = get_settings()
        self._canonical = Path(profile_dir).expanduser().resolve()
        self.lock_path: Path = locks_dir(settings.home) / _lock_filename(
            self._canonical
        )
        self._fd: int | None = None
        self._wait_seconds = float(settings.lease_wait_seconds)

    def _attempt(self, delay: float | None) -> bool:

        try:
            self._acquire_kernel_lock()
        except ProfileLockedError:
            if delay is None:
                raise
            return False
        return True

    def _register_same_process_fail_fast(self) -> None:
        with _registry_guard:
            if self._canonical in _registry:
                _raise_locked(
                    "already held in this process",
                    self._canonical,
                )
            _registry[self._canonical] = self

    def _unregister(self) -> None:
        with _registry_guard:
            if _registry.get(self._canonical) is self:
                del _registry[self._canonical]

    def release(self) -> None:
        if self._fd is not None:
            fd, self._fd = self._fd, None
            try:
                _unlock(fd)
            finally:
                os.close(fd)
        self._unregister()

    async def aacquire(self) -> ProfileLease:
        self._register_same_process_fail_fast()
        deadline = (
            time.monotonic() + self._wait_seconds if self._wait_seconds > 0 else None
        )

        try:
            while True:
                delay = _retry_delay(deadline)
                if self._attempt(delay):
                    return self
                assert delay is not None
                await asyncio.sleep(delay)
        except BaseException:
            self._unregister()
            raise

    async def __aenter__(self) -> ProfileLease:
        return await self.aacquire()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()

    def _acquire_kernel_lock(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        if self.lock_path.is_symlink():
            raise SecurityError(
                f"refusing to follow a symlinked lock path: {self.lock_path}",
                remediation_hint="Remove the symlink at the lock path and retry.",
            )

        flags = (
            os.O_RDWR
            | os.O_CREAT
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0)
        )
        fd = os.open(self.lock_path, flags, 0o600)
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
                os.lseek(fd, 0, os.SEEK_SET)
            try:
                _lock_nonblocking(fd)
            except OSError as exc:
                _raise_locked(
                    f"held by another process ({exc})",
                    self._canonical,
                    cause=exc,
                )

            metadata = {
                "version": _METADATA_VERSION,
                "pid": os.getpid(),
                "process_start_time": _PROCESS_OBSERVED_START,
                "profile_name": self._canonical.name,
                "owner_token": uuid.uuid4().hex,
            }
            payload = json.dumps(metadata).encode("utf-8")

            os.lseek(fd, 1, os.SEEK_SET)
            os.write(fd, payload)
            os.ftruncate(fd, 1 + len(payload))
        except Exception:
            os.close(fd)
            raise
        self._fd = fd
