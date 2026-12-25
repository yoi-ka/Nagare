"""Flow 项目解析与按 profile 隔离的内存短缓存。"""

import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from core import ConfigurationError, get_logger, get_settings
from flow.client import FlowApiClient
from flow.schemas import ProjectInfo, is_media_uuid

log = get_logger(__name__)

_PROJECT_CACHE_TTL_S = 300.0
_PROJECT_LIST_LIMIT = 100
_PROJECT_CACHE: dict[str, tuple[float, list[ProjectInfo]]] = {}


@dataclass(frozen=True)
class ResolvedProject:
    """解析后的目标项目及其来源信息。"""

    project_id: str
    title: str | None = None
    auto_reused: bool = False

    def result_fields(self, *, project_id: str | None = None) -> dict[str, Any]:
        """构建返回载荷中的项目字段。"""
        effective_id = project_id or self.project_id
        fields: dict[str, Any] = {"project_id": effective_id}
        if effective_id == self.project_id:
            if self.title:
                fields["project_name"] = self.title
            if self.auto_reused:
                fields["project_auto_reused"] = True
        return fields


def get_cached_projects(profile: str) -> list[ProjectInfo] | None:
    """读取未过期的项目列表缓存。"""
    entry = _PROJECT_CACHE.get(profile)
    if entry is None:
        return None
    expires_at, items = entry
    if time.monotonic() >= expires_at:
        _PROJECT_CACHE.pop(profile, None)
        return None
    return list(items)


def set_cached_projects(profile: str, items: Sequence[ProjectInfo]) -> None:
    """写入项目列表缓存。"""
    _PROJECT_CACHE[profile] = (
        time.monotonic() + _PROJECT_CACHE_TTL_S,
        list(items),
    )


def cache_list_result(
    profile: str, items: Sequence[ProjectInfo], *, limit: int
) -> None:
    """仅在列表完整时写入缓存，避免截断结果遮蔽重名。"""
    if len(items) < limit or limit >= _PROJECT_LIST_LIMIT:
        set_cached_projects(profile, items)


def cache_project_created(profile: str, item: ProjectInfo) -> None:
    """在现有有效缓存头部插入新建项目。"""
    items = get_cached_projects(profile)
    if items is None:
        return
    deduped = [p for p in items if p.project_id != item.project_id]
    set_cached_projects(profile, [item, *deduped])


def cache_project_renamed(profile: str, project_id: str, new_title: str) -> None:
    """在现有有效缓存中原地更新项目标题。"""
    items = get_cached_projects(profile)
    if items is None:
        return
    updated = [
        ProjectInfo(project_id=p.project_id, title=new_title)
        if p.project_id == project_id
        else p
        for p in items
    ]
    set_cached_projects(profile, updated)


def cache_project_deleted(profile: str, project_id: str) -> None:
    """在现有有效缓存中移除已删除项目。"""
    items = get_cached_projects(profile)
    if items is None:
        return
    set_cached_projects(profile, [p for p in items if p.project_id != project_id])


def invalidate_project_cache(profile: str | None = None) -> None:
    """清空指定 profile 或全部项目缓存。"""
    if profile is None:
        _PROJECT_CACHE.clear()
    else:
        _PROJECT_CACHE.pop(profile, None)


def lookup_cached_project_title(profile: str, project_id: str) -> str | None:
    """从有效缓存反查项目标题（不发 RPC）。"""
    items = get_cached_projects(profile)
    if items is None:
        return None
    for item in items:
        if item.project_id == project_id:
            return item.title or None
    return None


def _match_projects_by_name(
    projects: Sequence[ProjectInfo], name: str
) -> list[ProjectInfo]:
    target = name.strip().casefold()
    return [p for p in projects if p.title.strip().casefold() == target]


async def _refresh_project_cache(
    client: FlowApiClient, profile: str
) -> list[ProjectInfo]:
    items = await client.list_projects(limit=_PROJECT_LIST_LIMIT)
    set_cached_projects(profile, items)
    return items


def effective_project_ref(
    project: str | None, profile: str, *, use_default: bool = True
) -> str | None:
    """解析输入项目引用：显式传入优先，否则按需读取默认配置。"""
    if project is not None and (cleaned := project.strip()):
        return cleaned
    if use_default:
        return get_settings().project_for(profile)
    return None


async def resolve_project(
    client: FlowApiClient,
    *,
    profile: str,
    project: str | None,
    allow_create: bool = False,
    allow_recent: bool = False,
    use_default: bool = True,
) -> ResolvedProject:
    """解析项目引用（UUID 或项目名）；重名先强刷再报错，未传时按需复用最近项目或新建。"""
    raw = effective_project_ref(project, profile, use_default=use_default)
    if raw is not None:
        if is_media_uuid(raw):
            return ResolvedProject(
                project_id=raw,
                title=lookup_cached_project_title(profile, raw),
            )
        cached = get_cached_projects(profile)
        from_cache = cached is not None
        projects = (
            cached if cached is not None else await _refresh_project_cache(client, profile)
        )
        matches = _match_projects_by_name(projects, raw)
        if from_cache and len(matches) != 1:
            projects = await _refresh_project_cache(client, profile)
            matches = _match_projects_by_name(projects, raw)
        if len(matches) == 1:
            return ResolvedProject(
                project_id=matches[0].project_id,
                title=matches[0].title or raw,
            )
        if len(matches) > 1:
            candidates = ", ".join(f"{m.title!r} ({m.project_id})" for m in matches)
            raise ConfigurationError(
                detail=f"Multiple Flow projects match {raw!r}: {candidates}.",
                status=400,
                remediation_hint=(
                    "Pass the target project's UUID in 'project', or rename duplicates first."
                ),
            )
        if allow_create:
            created = await client.create_project(title=raw)
            cache_project_created(profile, created)
            return ResolvedProject(
                project_id=created.project_id,
                title=created.title or raw,
            )
        raise ConfigurationError(
            detail=f"Flow project {raw!r} not found.",
            status=400,
            remediation_hint=(
                "Call project(action='list') to inspect projects, or pass a valid name or UUID."
            ),
        )

    if not allow_recent:
        raise ConfigurationError(
            detail="project is required.",
            status=400,
            remediation_hint="Pass 'project' (name or UUID) or set NAGARE_PROJECT.",
        )
    existing = await client.list_projects(limit=1)
    if existing:
        log.info(
            "project.reused_recent",
            project_id=existing[0].project_id,
            title=existing[0].title,
        )
        return ResolvedProject(
            project_id=existing[0].project_id,
            title=existing[0].title or None,
            auto_reused=True,
        )
    created = await client.create_project()
    set_cached_projects(profile, [created])
    return ResolvedProject(
        project_id=created.project_id,
        title=created.title or None,
    )
