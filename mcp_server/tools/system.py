"""Read-only system, profile, credit, and catalog MCP tools."""

from typing import Annotated, Any, Literal

from pydantic import Field

from services import flow_service

from ..server import server
from ._common import (
    DEFAULT_PROFILE,
    bad_param,
    confirmation_required,
    guarded,
    log,
    resolve_and_validate_profile,
    validate_project,
)


@server.tool(
    name="list_models",
    description=(
        "List available image, video, and upscaler models (defaults, aspects, reference caps, "
        "durations, resolutions, thinking levels, credit costs). Includes music_models when Flow Music is signed in."
    ),
)
@guarded
async def list_models(
    profile: str = DEFAULT_PROFILE,
    refresh: bool = False,
) -> dict[str, Any]:
    """返回当前账号的图像与视频模型目录。"""
    resolved = resolve_and_validate_profile(profile)
    if isinstance(resolved, dict):
        return resolved
    return await flow_service.list_models(profile=resolved, refresh=refresh)


@server.tool(
    name="get_credits",
    description=(
        "Read credit balance for one profile or all_profiles=true. "
        "Set refresh=true to renew an expired session. "
        "Use history_limit>0 or since/until (YYYY-MM-DD or ISO timestamp) to include local spend records, "
        "or history_only=true to read only the ledger without opening a browser. "
        "Includes music_credits when Flow Music is signed in."
    ),
)
@guarded
async def get_credits(
    profile: str = DEFAULT_PROFILE,
    all_profiles: bool = False,
    refresh: bool = False,
    history_limit: Annotated[int, Field(ge=0, le=200)] = 0,
    history_only: bool = False,
    since: str | None = None,
    until: str | None = None,
) -> dict[str, Any]:
    """查询单个或全部 profile 的 Flow 积分余额与本地消费记录。"""
    try:
        flow_service.validate_time_range(since, until)
    except ValueError as exc:
        return bad_param("Invalid Time Range", str(exc))
    if all_profiles:
        return await flow_service.get_credits(
            all_profiles=True,
            refresh=refresh,
            history_limit=history_limit,
            history_only=history_only,
            since=since,
            until=until,
        )
    resolved = resolve_and_validate_profile(profile)
    if isinstance(resolved, dict):
        return resolved
    return await flow_service.get_credits(
        profile=resolved,
        refresh=refresh,
        history_limit=history_limit,
        history_only=history_only,
        since=since,
        until=until,
    )


@server.tool(
    name="auth_status",
    description=(
        "Non-interactive session health check. "
        "Returns status='authenticated' when valid, otherwise isError=true. Includes Flow Music auth state under 'music'."
    ),
)
@guarded
async def auth_status(profile: str = DEFAULT_PROFILE) -> dict[str, Any]:
    """无交互探测当前 profile 的 Flow 登录态。"""
    resolved = resolve_and_validate_profile(profile)
    if isinstance(resolved, dict):
        return resolved
    log.info("mcp.tool.auth_status", profile=resolved)
    return await flow_service.auth_status(profile=resolved)


@server.tool(
    name="project",
    description=(
        "Manage Flow projects: action='list' | 'create' | 'rename' | 'delete'. "
        "'rename' requires project_id and title; 'delete' requires project_id and confirm=True."
    ),
)
@guarded
async def project(
    action: Literal["list", "create", "rename", "delete"] = "list",
    project_id: str | None = None,
    title: str | None = None,
    limit: Annotated[int, Field(ge=1, le=100)] = 21,
    confirm: bool = False,
    profile: str = DEFAULT_PROFILE,
) -> dict[str, Any]:
    """统一管理 Flow 项目（列表、新建、重命名、删除）。"""
    if (proj_err := validate_project(project_id)) is not None:
        return proj_err
    clean_title = title.strip() if title and title.strip() else None
    if action in ("rename", "delete") and not project_id:
        return bad_param(
            "Project Required", f"action={action!r} requires 'project_id'."
        )
    if action == "rename" and not clean_title:
        return bad_param(
            "Title Required", "action='rename' requires a non-blank 'title'."
        )
    if action == "delete" and not confirm:
        return confirmation_required(
            detail=(
                f"Deleting Flow project {project_id!r} removes the project and its items. "
                "Call with confirm=True to confirm deletion."
            ),
            remediation_hint=(
                "Call project with action='delete' and confirm=True to confirm."
            ),
        )

    resolved = resolve_and_validate_profile(profile)
    if isinstance(resolved, dict):
        return resolved
    log.info("mcp.tool.project", action=action, project_id=project_id, profile=resolved)
    return await flow_service.manage_project(
        action=action,
        project_id=project_id,
        title=clean_title,
        limit=limit,
        profile=resolved,
    )
