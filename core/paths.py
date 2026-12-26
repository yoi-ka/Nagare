import asyncio
import os
import re
import sys
from datetime import date
from pathlib import Path
from uuid import uuid4

from .errors import (
    Charged,
    ConfigurationError,
    NextAction,
)

_SAFE_ID_RE = re.compile(r"^[\w\-]{1,128}$")
# 整串校验用 fullmatch，文本提取用 search/findall
UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE,
)

APP_NAME = "nagare"


def default_home() -> Path:
    if sys.platform == "win32":
        base = Path(
            os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")
        )
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(
            os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share")
        )
    return base / APP_NAME


def default_output_dir() -> Path:
    return Path.home() / "Downloads" / APP_NAME


def get_cookies_path(pdir: Path) -> Path:
    for candidate in (
        pdir / "Default" / "Network" / "Cookies",
        pdir / "Default" / "Cookies",
        pdir / "Cookies",
    ):
        if candidate.exists():
            return candidate
    raise FileNotFoundError(f"No Chrome Cookies file found under {pdir}")


def locks_dir(home: Path) -> Path:
    return home / "locks"


def logs_dir(home: Path) -> Path:
    return home / "logs"


def validate_job_id(job_id: str) -> str:
    if not _SAFE_ID_RE.match(job_id):
        msg = f"Unsafe job_id returned by API: {job_id!r}"
        raise ValueError(msg)
    return job_id


def resolve_batch_output_dir(
    *,
    cli_override: Path | None,
    config_value: str | None = None,
    output_root: Path,
    kind: str = "images",
) -> Path:
    if cli_override is not None:
        return cli_override.expanduser()
    if config_value is not None:
        return Path(config_value).expanduser()
    return output_root.expanduser() / kind / date.today().isoformat()


def image_output_dir(output_dir: Path, on: date | None = None) -> Path:
    return output_dir / "images" / (on or date.today()).isoformat()


def video_output_dir(output_dir: Path, on: date | None = None) -> Path:
    return output_dir / "videos" / (on or date.today()).isoformat()


def music_output_dir(output_dir: Path, on: date | None = None) -> Path:
    return output_dir / "music" / (on or date.today()).isoformat()


def extend_output_path(output_dir: Path, *, media_id: str) -> Path:
    path = video_output_dir(output_dir) / f"{media_id}_extend.mp4"
    return (
        path.with_name(f"{path.stem}-{uuid4().hex[:8]}.mp4") if path.exists() else path
    )


def image_output_path(
    output_dir: Path,
    *,
    job_id: str,
    index: int = 1,
    on: date | None = None,
) -> Path:
    return (
        image_output_dir(output_dir, on=on) / f"{validate_job_id(job_id)}_{index}.png"
    )


def numbered_path(path: Path, number: int) -> Path:
    return path.parent / f"{path.stem}_{number}{path.suffix}"


def _write_local(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


async def write_asset_async(
    target: Path,
    data: bytes,
    *,
    charged: Charged = "maybe",
    next_action: NextAction = "reconcile",
) -> None:
    try:
        await asyncio.to_thread(_write_local, target, data)
    except OSError as exc:
        raise ConfigurationError(
            detail=f"Could not write the output file ({exc.strerror or type(exc).__name__})",
            remediation_hint=(
                "Point --out (or NAGARE_OUTPUT_DIR) at a location this process can write. "
                "The asset is still in the Flow project."
            ),
            charged=charged,
            next_action=next_action,
        ) from exc
