from pathlib import Path

from core import get_settings

from .browser_manager import (
    ContextHttpResponse,
    browser_proxy_kwargs,
    context_http_get,
    disable_features_args,
    ensure_profile_engine_compatible,
    profile_in_use_error,
    window_position_args,
)
from .login import GOOGLE_REJECTED_BROWSER_ROUTE, login_music_profile, login_profile
from .music_session import (
    FLOW_MUSIC_API_PREFIX,
    FLOW_MUSIC_SITE_URL,
    MusicSession,
    MusicSessionStore,
    MusicTokenManager,
    decode_cookie_value,
    join_cookie_chunks,
    refresh_music_session,
)
from .profile_lease import ProfileLease
from .profile_store import (
    NoDefaultProfileError,
    NoProfilesError,
    ProfileMeta,
    default_profile_root,
    get_default_profile,
    list_profiles,
    profile_dir,
    read_account_file,
    resolve_profile,
    status,
)
from .session import (
    FlowSessionOutcome,
    FlowSessionStatus,
    RenewResult,
    renew_profile,
    verify_flow_profile,
)

__all__ = [
    "FLOW_MUSIC_API_PREFIX",
    "FLOW_MUSIC_SITE_URL",
    "ContextHttpResponse",
    "FlowSessionOutcome",
    "FlowSessionStatus",
    "GOOGLE_REJECTED_BROWSER_ROUTE",
    "MusicSession",
    "MusicSessionStore",
    "MusicTokenManager",
    "NoDefaultProfileError",
    "NoProfilesError",
    "ProfileLease",
    "ProfileMeta",
    "RenewResult",
    "browser_proxy_kwargs",
    "context_http_get",
    "decode_cookie_value",
    "default_profile_root",
    "disable_features_args",
    "ensure_profile_engine_compatible",
    "get_default_profile",
    "join_cookie_chunks",
    "list_profiles",
    "login",
    "login_music",
    "login_music_profile",
    "profile_dir",
    "profile_in_use_error",
    "read_account_file",
    "refresh_music_session",
    "renew_profile",
    "resolve_profile",
    "status",
    "verify_flow_profile",
    "window_position_args",
]


async def login(name: str = "default", headless: bool = False) -> Path:
    pdir = profile_dir(name)
    await login_profile(pdir, headless=headless)
    return pdir


async def login_music(name: str = "default") -> MusicSession:
    pdir = profile_dir(name)
    proxy = get_settings().proxy_for(name)
    return await login_music_profile(pdir, proxy=proxy)
