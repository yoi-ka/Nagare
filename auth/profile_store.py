import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from core import CONFIG_FILENAME, SecurityError, get_cookies_path, get_settings

PROFILE_DIR_PREFIX = "profile_"
ACCOUNT_FILE = ".nagare_account"


@dataclass(frozen=True)
class ProfileMeta:
    name: str
    profile_dir: Path
    cookies_present: bool
    last_used_at: datetime | None
    is_default: bool
    google_account: str | None = None


class NoDefaultProfileError(RuntimeError):
    def __init__(self, available: list[str]):
        self.available = available
        msg = (
            "Cannot pick a default profile.\n"
            f"Available: {', '.join(available) if available else '(none)'}\n"
            "Set NAGARE_PROFILE or pass profile=<name>."
        )
        super().__init__(msg)


class NoProfilesError(RuntimeError):
    pass


def default_profile_root() -> Path:
    return get_settings().home


def profile_dir(name: str = "default") -> Path:
    return get_settings().profile_subdir(name)


def require_in_home(profile_path: Path, *, must_exist: bool = False) -> None:
    """校验 profile 目录位于 NAGARE_HOME 边界内。"""
    home = get_settings().home.resolve()
    try:
        resolved = profile_path.resolve(strict=must_exist)
        resolved.relative_to(home)
    except ValueError, OSError:
        msg = f"Profile directory {profile_path} is outside of NAGARE_HOME ({home})."
        raise SecurityError(msg) from None


def status(name: str = "default") -> dict[str, object]:
    pdir = profile_dir(name)
    try:
        cookies_file: Path | None = get_cookies_path(pdir)
    except FileNotFoundError:
        cookies_file = None

    return {
        "profile": str(pdir),
        "exists": pdir.exists(),
        "cookies_present": cookies_file is not None,
        "cookies_path": str(cookies_file) if cookies_file else None,
    }


def config_path() -> Path:

    return default_profile_root() / CONFIG_FILENAME


def list_profiles() -> list[ProfileMeta]:

    root = default_profile_root()
    if not root.exists():
        return []
    default_name = get_default_profile()
    out: list[ProfileMeta] = []
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or not entry.name.startswith(PROFILE_DIR_PREFIX):
            continue
        name = entry.name[len(PROFILE_DIR_PREFIX) :]
        s = status(name)
        last_used = _last_modified(entry)
        google_account = read_account_file(entry)
        out.append(
            ProfileMeta(
                name=name,
                profile_dir=entry,
                cookies_present=bool(s["cookies_present"]),
                last_used_at=last_used,
                is_default=(name == default_name),
                google_account=google_account,
            ),
        )
    return out


def get_default_profile() -> str | None:
    explicit = os.environ.get("NAGARE_PROFILE") or get_settings().profile
    if explicit:
        return explicit
    profiles = list_profiles()
    if len(profiles) == 1:
        return profiles[0].name
    return None


def resolve_profile(cli_flag: str | None) -> str:
    if cli_flag:
        return cli_flag
    env = os.environ.get("NAGARE_PROFILE")
    if env:
        return env
    default = get_default_profile()
    if default:
        return default
    profiles = list_profiles()
    if not profiles:
        if get_settings().browser_cdp_url:
            return "cdp"
        msg = (
            "No profiles found. Enable CDP (browser.cdp_url) "
            "or create a local profile."
        )
        raise NoProfilesError(msg)
    raise NoDefaultProfileError([p.name for p in profiles])


def read_account_file(profile_path: Path) -> str | None:

    account_file = profile_path / ACCOUNT_FILE
    try:
        raw = account_file.read_text(encoding="utf-8").strip()
    except OSError, UnicodeDecodeError:
        return None
    if not raw or "@" not in raw or '"' in raw or any(c.isspace() for c in raw):
        return None
    return raw


def write_account_file(profile_path: Path, email: str | None) -> None:
    account_file = profile_path / ACCOUNT_FILE
    if email:
        account_file.write_text(email, encoding="utf-8")
    else:
        account_file.unlink(missing_ok=True)


def _last_modified(path: Path) -> datetime | None:
    try:
        candidates = [path]
        try:
            candidates.append(get_cookies_path(path))
        except FileNotFoundError:
            pass
        ts = max(p.stat().st_mtime for p in candidates)
        return datetime.fromtimestamp(ts, tz=UTC)
    except OSError:
        return None
