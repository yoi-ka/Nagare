"""MCP tools for Flow media recovery, trash, and restore."""

from typing import Any

from services import flow_service

from ..server import server
from ._common import (
    bad_param,
    confirmation_required,
    guarded,
    log,
    resolve_and_validate_profile,
    resolve_out_dir,
    validate_project,
)


@server.tool(
    name="download_media",
    description="Download an already-generated Flow video to disk by media_id and project_id.",
)
@guarded
async def download_media(
    media_id: str,
    project_id: str | None = None,
    out_dir: str | None = None,
    profile: str | None = None,
) -> dict[str, Any]:
    """按 media_id 与 project_id 补下载已生成的视频到本地。"""
    if (proj_err := validate_project(project_id)) is not None:
        return proj_err
    log.info(
        "mcp.tool.download_media",
        media_id=media_id,
        project_id=project_id,
        profile=profile,
    )
    if isinstance(safe_out_dir := resolve_out_dir(out_dir or None), dict):
        return safe_out_dir
    resolved = resolve_and_validate_profile(profile) if profile is not None else None
    if isinstance(resolved, dict):
        return resolved
    return await flow_service.download_media(
        media_id=media_id,
        project_id=project_id,
        out_dir=safe_out_dir,
        profile=resolved,
    )


@server.tool(
    name="media_trash",
    description=(
        "Move a Flow image or video to Trash (recoverable via media_restore). "
        "Requires confirm=True."
    ),
)
@guarded
async def media_trash(
    media_id: str,
    project_id: str | None = None,
    profile: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Move media to Flow's Trash. Requires confirm=True."""
    if not media_id or not media_id.strip():
        return bad_param("Invalid Media ID", "media_id must not be empty or blank.")
    if (proj_err := validate_project(project_id)) is not None:
        return proj_err
    if not confirm:
        return confirmation_required(
            detail=(
                f"Moving media {media_id!r} to Flow's Trash hides it from project views. "
                "Call with confirm=True to confirm trashing this item."
            ),
            remediation_hint=(
                "Call media_trash with confirm=True to confirm trashing this item."
            ),
        )

    resolved: str | None = None
    if profile is not None:
        checked = resolve_and_validate_profile(profile)
        if isinstance(checked, dict):
            return checked
        resolved = checked

    return await flow_service.trash_media(
        media_id=media_id, project_id=project_id, profile=resolved
    )


@server.tool(
    name="media_restore",
    description="Restore a trashed Flow image or video back to its project.",
)
@guarded
async def media_restore(
    media_id: str,
    project_id: str | None = None,
    profile: str | None = None,
) -> dict[str, Any]:
    """Restore media from Flow's Trash."""
    if not media_id or not media_id.strip():
        return bad_param("Invalid Media ID", "media_id must not be empty or blank.")
    if (proj_err := validate_project(project_id)) is not None:
        return proj_err

    resolved: str | None = None
    if profile is not None:
        checked = resolve_and_validate_profile(profile)
        if isinstance(checked, dict):
            return checked
        resolved = checked

    return await flow_service.restore_media(
        media_id=media_id, project_id=project_id, profile=resolved
    )
