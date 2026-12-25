"""按 media_id + project_id 补下载已生成视频到本地（不消耗积分）。"""

from dataclasses import dataclass
from pathlib import Path

from auth import profile_dir as resolve_profile_dir
from auth import resolve_profile
from core import ConfigurationError, get_logger, get_settings, video_output_dir

from .projects import effective_project_ref, resolve_project

log = get_logger(__name__)

_ROUTE = "data.download"


@dataclass(frozen=True)
class DownloadedMedia:
    """视频补下载结果。"""

    media_id: str
    workflow_id: str
    profile_name: str
    project_id: str
    path: Path
    bytes: int
    project_name: str | None = None


async def download_media(
    *,
    media_id: str,
    project: str | None = None,
    profile: str | None = None,
    out_dir: Path | None = None,
) -> DownloadedMedia:
    """按 media_id 与 project（名称或 UUID）从 Flow 恢复下载视频到本地。"""
    from flow.client import FlowApiClient  # noqa: PLC0415
    from flow.http import recover_clip  # noqa: PLC0415

    settings = get_settings()
    profile_name = profile if profile else resolve_profile(None)
    if not effective_project_ref(project, profile_name):
        raise ConfigurationError(
            detail="project is required to recover a video.",
            remediation_hint="Pass 'project' (name or UUID) or set NAGARE_PROJECT.",
            route=_ROUTE,
        )

    target_dir = out_dir or video_output_dir(settings.output_dir)
    profile_dir = resolve_profile_dir(profile_name)
    if not settings.browser_cdp_url and not profile_dir.exists():
        raise ConfigurationError(
            detail=f"No session directory for profile {profile_name!r}.",
            remediation_hint="Enable CDP or create a local profile session first.",
            route=_ROUTE,
        )

    async with FlowApiClient(profile_dir=profile_dir) as client:
        resolved_project = await resolve_project(
            client,
            profile=profile_name,
            project=project,
            allow_create=False,
            allow_recent=False,
        )
        clip = await recover_clip(
            client.page,
            project_id=resolved_project.project_id,
            media_id=media_id,
            out_dir=target_dir,
        )

    log.info(
        "data.download.recovered",
        media_id=media_id,
        profile=profile_name,
        path=str(clip.path),
        bytes=clip.bytes,
    )
    return DownloadedMedia(
        media_id=media_id,
        workflow_id=clip.workflow_id,
        profile_name=profile_name,
        project_id=resolved_project.project_id,
        project_name=resolved_project.title,
        path=clip.path,
        bytes=clip.bytes,
    )
