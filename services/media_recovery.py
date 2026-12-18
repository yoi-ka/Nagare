"""按 media_id + project_id 补下载已生成视频到本地（不消耗积分）。"""

from dataclasses import dataclass
from pathlib import Path

from auth import profile_dir as resolve_profile_dir
from auth import resolve_profile
from core import ConfigurationError, get_logger, get_settings, video_output_dir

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


async def download_media(
    *,
    media_id: str,
    project_id: str | None = None,
    profile: str | None = None,
    out_dir: Path | None = None,
) -> DownloadedMedia:
    """按 media_id 与 project_id 从 Flow 恢复下载视频到本地。"""
    from flow.client import FlowApiClient  # noqa: PLC0415
    from flow.http import recover_clip  # noqa: PLC0415

    settings = get_settings()
    profile_name = profile if profile else resolve_profile(None)
    resolved_project = (project_id.strip() if project_id else None) or settings.project_for(
        profile_name
    )
    if not resolved_project:
        raise ConfigurationError(
            detail="project_id is required to recover a video.",
            remediation_hint="Pass project_id explicitly or set NAGARE_PROJECT.",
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
        clip = await recover_clip(
            client.page,
            project_id=resolved_project,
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
        project_id=resolved_project,
        path=clip.path,
        bytes=clip.bytes,
    )
