"""Flow 积分额度查询服务。"""

from dataclasses import asdict, fields
from typing import Any

from auth import (
    ProfileMeta,
    get_default_profile,
    list_profiles,
    renew_profile,
    resolve_profile,
)
from core import (
    AuthExpiredError,
    GFlowError,
    ProfileEngineDowngradeError,
    ProfileLockedError,
    SecurityError,
    get_logger,
    get_settings,
)
from flow.client import FlowApiClient
from flow.schemas import CreditsInfo

log = get_logger(__name__)


def _profile_meta(name: str) -> ProfileMeta:
    for meta in list_profiles():
        if meta.name == name:
            return meta
    return ProfileMeta(
        name=name,
        profile_dir=get_settings().profile_subdir(name),
        cookies_present=False,
        last_used_at=None,
        is_default=(get_default_profile() == name),
    )


def _success(meta: ProfileMeta, info: CreditsInfo) -> dict[str, Any]:
    return {
        "status": "ok",
        "profile": meta.name,
        "is_default": meta.is_default,
        "email": meta.google_account,
        "authenticated": True,
        **asdict(info),
    }


async def _fetch_once(meta: ProfileMeta) -> dict[str, Any]:
    async with FlowApiClient(profile_dir=meta.profile_dir) as client:
        info = await client.get_credits()
    log.info("credits.read", profile=meta.name, source="page")
    return _success(meta, info)


async def _fetch(
    meta: ProfileMeta, *, refresh: bool = False
) -> dict[str, Any]:
    try:
        return await _fetch_once(meta)
    except AuthExpiredError as exc:
        if not refresh or get_settings().browser_cdp_url:
            raise
        expired = exc
    log.info(
        "credits.refresh_renewing", profile=meta.name, error_type=type(expired).__name__
    )
    try:
        result = await renew_profile(meta.profile_dir, source="credits_refresh")
    except ProfileLockedError, ProfileEngineDowngradeError:
        raise
    except Exception as exc:  # noqa: BLE001
        # 续期未执行时沿用首次读取的过期诊断
        log.info(
            "credits.refresh_failed", profile=meta.name, error_type=type(exc).__name__
        )
        raise expired from exc
    if not result.renewed:
        log.info(
            "credits.refresh_failed",
            profile=meta.name,
            outcome=result.verdict.outcome.value,
            landing=result.landing,
        )
        raise expired
    return await _fetch_once(meta)


async def inspect_profile(
    profile: str | None, *, refresh: bool = False
) -> dict[str, Any]:
    """查询单个 profile 积分，refresh=True 时先尝试无头续期。"""

    resolved = resolve_profile(profile)
    return await _fetch(_profile_meta(resolved), refresh=refresh)


def _failure(meta: ProfileMeta, exc: BaseException) -> dict[str, Any]:
    remediation: str | None = None
    if isinstance(exc, GFlowError):
        error = exc.title
        error_type = type(exc).__name__
        remediation = exc.remediation_hint or None
    else:
        error_type = type(exc).__name__
        error = f"Unexpected {error_type}"
    return {
        "status": "error",
        "profile": meta.name,
        "is_default": meta.is_default,
        "email": meta.google_account,
        "authenticated": False,
        **{field.name: None for field in fields(CreditsInfo)},
        "error": error,
        "error_type": error_type,
        "remediation_hint": remediation,
    }


async def inspect_all_profiles(*, refresh: bool = False) -> dict[str, Any]:
    """Inspect all saved profiles sequentially, preserving partial results.

    With ``refresh``, each expired session is renewed headlessly and asked again.
    """

    profiles = list_profiles()
    if not profiles and get_settings().browser_cdp_url:
        profiles = [_profile_meta("cdp")]
    snapshots: list[dict[str, Any]] = []
    for meta in profiles:
        try:
            snapshots.append(await _fetch(meta, refresh=refresh))
        except SecurityError:
            raise
        except (
            Exception
        ) as exc:  # noqa: BLE001 — preserve partial cross-profile results
            snapshots.append(_failure(meta, exc))
    successful = [item for item in snapshots if item["authenticated"]]
    return {
        "status": "ok" if len(successful) == len(snapshots) else "partial",
        "profiles": snapshots,
        "total_credits": sum(int(item["credits"]) for item in successful),
        "count": len(snapshots),
    }
