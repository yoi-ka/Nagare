"""Flow 积分额度查询服务。"""

import json
import re
from dataclasses import asdict, fields
from datetime import datetime
from pathlib import Path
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
    logs_dir,
)
from flow.client import FlowApiClient
from flow.schemas import CreditsInfo

log = get_logger(__name__)

CREDITS_DIR_NAME = "credits"
_MONTH_STEM_RE = re.compile(r"^\d{4}-\d{2}$")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def credits_dir() -> Path:
    return logs_dir(get_settings().home) / CREDITS_DIR_NAME


def credits_log_path(at: datetime | None = None) -> Path:
    dt = at or datetime.now().astimezone()
    return credits_dir() / f"{dt:%Y-%m}.jsonl"


def parse_time_bound(raw: str, *, end: bool = False) -> datetime:
    """解析 YYYY-MM-DD 或 ISO 时间戳到本地时区 datetime。"""
    text = raw.strip()
    if not text:
        raise ValueError("Time bound must not be empty.")
    local_tz = datetime.now().astimezone().tzinfo
    if _DATE_ONLY_RE.fullmatch(text):
        year, month, day = (int(part) for part in text.split("-"))
        if end:
            return datetime(year, month, day, 23, 59, 59, 999999, tzinfo=local_tz)
        return datetime(year, month, day, 0, 0, 0, tzinfo=local_tz)
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=local_tz)
    return dt.astimezone(local_tz)


async def read_credit_balance(client: FlowApiClient) -> int | None:
    """读取当前 Flow 积分余额；失败时记录 warning 并返回 None。"""
    try:
        return (await client.get_credits()).credits
    except Exception as exc:  # noqa: BLE001
        log.warning("credits.balance_read_failed", error=type(exc).__name__)
        return None


def record_spend(
    *,
    profile: str,
    operation: str,
    credits_before: int | None,
    credits_after: int | None,
    quoted_credits: int | None = None,
    model: str | None = None,
    project_id: str | None = None,
    media_id: str | None = None,
    prompt: str | None = None,
    credit_pool: str | None = None,
) -> dict[str, int | None]:
    """计算本次花费并追加写入当月本地 JSONL 消费账本，返回花费与余额字段。"""
    if (
        credits_before is not None
        and credits_after is not None
        and credits_before >= credits_after
    ):
        spent: int | None = credits_before - credits_after
    else:
        spent = quoted_credits

    now = datetime.now().astimezone()
    settings = get_settings()
    entry: dict[str, Any] = {
        "ts": now.isoformat(timespec="seconds"),
        "profile": profile,
        "operation": operation,
        "credits_spent": spent,
        "credits_remaining": credits_after,
    }
    if quoted_credits is not None:
        entry["quoted_credits"] = quoted_credits
    if model is not None:
        entry["model"] = model
    if project_id is not None:
        entry["project_id"] = project_id
    if media_id is not None:
        entry["media_id"] = media_id
    if credit_pool is not None:
        entry["credit_pool"] = credit_pool
    if prompt is not None:
        if settings.history_prompts == "redacted":
            entry["prompt"] = "[redacted]"
        else:
            entry["prompt"] = " ".join(prompt.split())[:120]

    path = credits_log_path(now)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as exc:
        log.warning("credits.ledger_write_failed", path=str(path), error=str(exc))

    return {"credits_spent": spent, "credits_remaining": credits_after}


def read_spend_history(
    *,
    profile: str | None = None,
    limit: int = 50,
    since: str | None = None,
    until: str | None = None,
) -> dict[str, Any]:
    """读取按月切分的本地消费账本，支持时间范围过滤与按天汇总。"""
    since_dt = parse_time_bound(since, end=False) if since is not None else None
    until_dt = parse_time_bound(until, end=True) if until is not None else None
    if since_dt is not None and until_dt is not None and since_dt > until_dt:
        raise ValueError("'since' must be earlier than or equal to 'until'.")

    local_tz = datetime.now().astimezone().tzinfo
    base_dir = credits_dir()
    matched: list[dict[str, Any]] = []
    by_day: dict[str, dict[str, Any]] = {}

    if base_dir.exists():
        for path in sorted(base_dir.glob("*.jsonl")):
            if _MONTH_STEM_RE.fullmatch(path.stem):
                if since_dt is not None and path.stem < f"{since_dt:%Y-%m}":
                    continue
                if until_dt is not None and path.stem > f"{until_dt:%Y-%m}":
                    continue
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except OSError as exc:
                log.warning(
                    "credits.ledger_read_failed", path=str(path), error=str(exc)
                )
                continue
            for raw in lines:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    item = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(item, dict):
                    continue
                if profile is not None and item.get("profile") != profile:
                    continue
                ts_raw = item.get("ts")
                ts_dt: datetime | None = None
                if isinstance(ts_raw, str):
                    try:
                        parsed = datetime.fromisoformat(ts_raw)
                        ts_dt = (
                            parsed.replace(tzinfo=local_tz)
                            if parsed.tzinfo is None
                            else parsed.astimezone(local_tz)
                        )
                    except ValueError:
                        ts_dt = None
                if since_dt is not None or until_dt is not None:
                    if ts_dt is None:
                        continue
                    if since_dt is not None and ts_dt < since_dt:
                        continue
                    if until_dt is not None and ts_dt > until_dt:
                        continue
                matched.append(item)
                if ts_dt is not None:
                    day_key = f"{ts_dt:%Y-%m-%d}"
                    bucket = by_day.setdefault(
                        day_key, {"count": 0, "spent_by_pool": {}}
                    )
                    bucket["count"] += 1
                    spent_val = item.get("credits_spent")
                    if isinstance(spent_val, int):
                        pool = str(item.get("credit_pool") or "flow")
                        spent_by_pool: dict[str, int] = bucket["spent_by_pool"]
                        spent_by_pool[pool] = spent_by_pool.get(pool, 0) + spent_val

    by_day_sorted = dict(sorted(by_day.items(), reverse=True))
    matched.reverse()
    recent = matched[: max(0, limit)]
    total_spent_by_pool: dict[str, int] = {}
    for entry in recent:
        spent_val = entry.get("credits_spent")
        if isinstance(spent_val, int):
            pool = str(entry.get("credit_pool") or "flow")
            total_spent_by_pool[pool] = total_spent_by_pool.get(pool, 0) + spent_val
    range_total_spent_by_pool: dict[str, int] = {}
    for entry in matched:
        spent_val = entry.get("credits_spent")
        if isinstance(spent_val, int):
            pool = str(entry.get("credit_pool") or "flow")
            range_total_spent_by_pool[pool] = (
                range_total_spent_by_pool.get(pool, 0) + spent_val
            )
    return {
        "status": "ok",
        "ledger_dir": str(base_dir),
        "profile": profile,
        "since": since,
        "until": until,
        "count": len(recent),
        "total_entries": len(matched),
        "total_spent_by_pool": total_spent_by_pool,
        "range_total_spent_by_pool": range_total_spent_by_pool,
        "by_day": by_day_sorted,
        "entries": recent,
    }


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
