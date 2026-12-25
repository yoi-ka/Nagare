"""媒体回收站与恢复服务（RPC pGCYOe）。"""

from dataclasses import dataclass
from typing import Any

from auth import resolve_profile
from core import ConfigurationError, WireFormatError, get_settings
from flow.client import FlowApiClient

from .projects import effective_project_ref, resolve_project


@dataclass(frozen=True)
class MediaTrashResult:
    """媒体移入回收站或恢复的结果。"""

    media_id: str
    project_id: str
    workflow_id: str
    profile_name: str
    status: str  # "trashed" or "restored"
    archived: bool = False
    restore_hint: str | None = None
    charged: str = "no"
    project_name: str | None = None

    def as_json(self) -> dict[str, Any]:
        """转换为工具返回的 JSON 字典。"""
        data: dict[str, Any] = {
            "media_id": self.media_id,
            "project_id": self.project_id,
            "workflow_id": self.workflow_id,
            "profile": self.profile_name,
            "status": self.status,
            "archived": self.archived,
            "charged": self.charged,
        }
        if self.project_name:
            data["project_name"] = self.project_name
        if self.restore_hint is not None:
            data["restore_hint"] = self.restore_hint
        return data


async def set_archived_media_service(
    target_id: str,
    *,
    archived: bool,
    profile: str | None = None,
    project: str | None = None,
    route: str | None = None,
) -> MediaTrashResult:
    """通过 RPC pGCYOe 将媒体移入回收站或恢复。"""
    action = "trash" if archived else "restore"
    resolved_route = route or f"media.{action}"
    clean_id = target_id.strip() if target_id else ""
    if not clean_id:
        raise ConfigurationError(
            detail="Media identifier must not be empty or blank.",
            route=resolved_route,
            charged="no",
            remediation_hint="Pass a valid media_id/workflow_id and project.",
        )

    settings = get_settings()
    profile_name = profile if profile else resolve_profile(None)
    if not effective_project_ref(project, profile_name):
        raise ConfigurationError(
            detail="project is required.",
            route=resolved_route,
            charged="no",
            remediation_hint="Pass 'project' (name or UUID) or set NAGARE_PROJECT.",
        )

    profile_dir = settings.profile_subdir(profile_name)

    async with FlowApiClient(profile_dir=profile_dir) as client:
        resolved_project = await resolve_project(
            client,
            profile=profile_name,
            project=project,
            allow_create=False,
            allow_recent=False,
        )
        client_fn = client.trash_media if archived else client.restore_media
        wire_res = await client_fn(clean_id, resolved_project.project_id)

    res_archived = wire_res.get("archived")
    if archived:
        if res_archived is not True:
            raise WireFormatError(
                f"pGCYOe response did not set archived flag to True: {res_archived!r}",
                charged="no",
            )
        final_archived = True
    else:
        final_archived = bool(res_archived) if res_archived is not None else False

    restore_hint = None
    if archived:
        parts = [f"media_id={clean_id!r}", f"project={resolved_project.project_id!r}"]
        if profile:
            parts.append(f"profile={profile!r}")
        restore_hint = f"Call media with action='restore', {', '.join(parts)}."

    return MediaTrashResult(
        media_id=clean_id,
        project_id=resolved_project.project_id,
        project_name=resolved_project.title,
        workflow_id=wire_res.get("workflow_id") or "",
        profile_name=profile_name,
        status="trashed" if archived else "restored",
        archived=final_archived,
        restore_hint=restore_hint,
    )


async def trash_media_service(
    target_id: str,
    *,
    profile: str | None = None,
    project: str | None = None,
    route: str = "media.trash",
) -> MediaTrashResult:
    """将媒体移入 Flow 回收站。"""
    return await set_archived_media_service(
        target_id, profile=profile, project=project, route=route, archived=True
    )


async def restore_media_service(
    target_id: str,
    *,
    profile: str | None = None,
    project: str | None = None,
    route: str = "media.restore",
) -> MediaTrashResult:
    """从 Flow 回收站恢复媒体。"""
    return await set_archived_media_service(
        target_id, profile=profile, project=project, route=route, archived=False
    )
