from pathlib import Path

from .browser_manager import (
    ContextHttpResponse,
    browser_proxy_kwargs,
    context_http_get,
    disable_features_args,
    ensure_profile_engine_compatible,
    profile_in_use_error,
    window_position_args,
)
from .login import GOOGLE_REJECTED_BROWSER_ROUTE, login_profile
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
    require_in_home,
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
    "ContextHttpResponse",
    "FlowSessionOutcome",
    "FlowSessionStatus",
    "GOOGLE_REJECTED_BROWSER_ROUTE",
    "NoDefaultProfileError",
    "NoProfilesError",
    "ProfileLease",
    "ProfileMeta",
    "RenewResult",
    "browser_proxy_kwargs",
    "context_http_get",
    "default_profile_root",
    "disable_features_args",
    "ensure_profile_engine_compatible",
    "get_default_profile",
    "list_profiles",
    "login",
    "profile_dir",
    "profile_in_use_error",
    "read_account_file",
    "renew_profile",
    "require_in_home",
    "resolve_profile",
    "status",
    "verify_flow_profile",
    "window_position_args",
]


async def login(name: str = "default", headless: bool = False) -> Path:
    pdir = profile_dir(name)
    await login_profile(pdir, headless=headless)
    return pdir
