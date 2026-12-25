"""MCP tool for Flow media recovery, trash, and restore."""

from typing import Any, Literal

from services import flow_service

from .._texts import TOOL_DESCRIPTIONS
from ..server import server
from ._common import (
    ExistingProjectParam,
    OutDirParam,
    bad_param,
    confirmation_required,
    guarded,
    log,
    resolve_and_validate_profile,
    resolve_out_dir,
    validate_project,
)


@server.tool(
    name="media",
    description=TOOL_DESCRIPTIONS["media"],
)
@guarded
async def media(
    action: Literal["download", "trash", "restore"],
    media_id: str,
    project: ExistingProjectParam = None,
    out_dir: OutDirParam = None,
    confirm: bool = False,
    profile: str | None = None,
) -> dict[str, Any]:
    """统一管理 Flow 媒体（补下载、移入回收站、从回收站恢复）。"""
    if not media_id or not media_id.strip():
        return bad_param("Invalid Media ID", "media_id must not be empty or blank.")
    if (proj_err := validate_project(project)) is not None:
        return proj_err

    if action == "download":
        log.info(
            "mcp.tool.media",
            action="download",
            media_id=media_id,
            project=project,
            profile=profile,
        )
        if isinstance(safe_out_dir := resolve_out_dir(out_dir or None), dict):
            return safe_out_dir
        resolved = (
            resolve_and_validate_profile(profile) if profile is not None else None
        )
        if isinstance(resolved, dict):
            return resolved
        return await flow_service.download_media(
            media_id=media_id,
            project=project,
            out_dir=safe_out_dir,
            profile=resolved,
        )

    if action == "trash" and not confirm:
        return confirmation_required(
            detail=(
                f"Moving media {media_id!r} to Flow's Trash hides it from project views. "
                "Call with confirm=True to confirm trashing this item."
            ),
            remediation_hint=(
                "Call media with action='trash' and confirm=True to confirm."
            ),
        )

    resolved = None
    if profile is not None:
        checked = resolve_and_validate_profile(profile)
        if isinstance(checked, dict):
            return checked
        resolved = checked

    log.info(
        "mcp.tool.media",
        action=action,
        media_id=media_id,
        project=project,
        profile=resolved,
    )
    if action == "trash":
        return await flow_service.trash_media(
            media_id=media_id, project=project, profile=resolved
        )
    return await flow_service.restore_media(
        media_id=media_id, project=project, profile=resolved
    )
