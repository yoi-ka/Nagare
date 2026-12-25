"""Flow Music 模板短视频与 AI 卡点 Social video 生成编排。"""

import asyncio
import time
from pathlib import Path
from typing import Any

from core import ConfigurationError, FlowApiError

from .client import DEFAULT_MUSIC_MODEL, FlowMusicClient
from .clips import clip_basename
from .jobs import raise_generation_failure, run_job

VIDEO_PRESETS = ("modern", "player", "simple")
SOCIAL_VIDEO_LENGTHS = (8, 15)


def music_video_metadata(item: dict[str, Any]) -> dict[str, Any]:
    raw_inputs = item.get("inputs")
    inputs: dict[str, Any] = raw_inputs if isinstance(raw_inputs, dict) else {}
    raw: dict[str, Any] = {
        "id": item.get("id") or item.get("video_id") or item.get("job_id"),
        "clip_id": item.get("clip_id"),
        "status": item.get("status"),
        "title": item.get("title"),
        "video_url": item.get("video_url") or item.get("final_video_url") or item.get("url"),
        "thumbnail_url": item.get("thumbnail_url"),
        "length_s": (
            item.get("length_s")
            or item.get("duration_s")
            or item.get("video_duration_s")
            or inputs.get("duration_s")
        ),
        "privacy": item.get("privacy"),
        "created_at": item.get("created_at"),
    }
    return {k: v for k, v in raw.items() if v is not None}


async def create_template_video(
    client: FlowMusicClient,
    clip: dict[str, Any],
    *,
    preset: str = "modern",
    out_dir: Path | None = None,
    download: bool = True,
    timeout: float = 300.0,
    interval: float = 2.0,
) -> dict[str, Any]:
    """渲染 modern / player / simple 模板短视频，并可选下载到本地。"""
    if preset not in VIDEO_PRESETS:
        msg = f"Invalid preset {preset!r}; expected one of {', '.join(VIDEO_PRESETS)}."
        raise ConfigurationError(msg)

    res = await client.create_clip_video(str(clip["id"]), preset)
    video_url = res.get("video_url")
    job_id = res.get("job_id")
    if not video_url:
        if not job_id:
            raise FlowApiError(
                f"POST /video/clip returned neither video_url nor job_id: {res}",
                charged="no",
                route="flowmusic:video/clip",
            )
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st = await client.clip_video_status(str(job_id))
            if st.get("video_url"):
                video_url = st["video_url"]
                break
            status = str(st.get("status") or "").lower()
            if status in ("complete", "completed", "success"):
                break
            if status in ("failed", "failure", "error", "cancelled"):
                detail = st.get("error") or st.get("message") or st.get("detail") or st
                raise FlowApiError(
                    f"Template video failed: {detail}",
                    charged="no",
                    route="flowmusic:video/clip",
                )
            await asyncio.sleep(interval)

    if not video_url:
        raise FlowApiError(
            f"Template video timed out or returned no video_url (job_id={job_id}).",
            charged="no",
            route="flowmusic:video/clip",
        )

    out: dict[str, Any] = {
        "clip_id": str(clip["id"]),
        "preset": preset,
        "video_url": str(video_url),
    }
    if job_id:
        out["job_id"] = str(job_id)
    if download:
        if out_dir is None:
            raise ConfigurationError("out_dir is required when download=True.")
        dest = out_dir / f"{clip_basename(clip)}_{preset}.mp4"
        out["files"] = [str(await client.download_url_to(str(video_url), dest))]
    return out


async def create_social_video(
    client: FlowMusicClient,
    clip: dict[str, Any],
    *,
    length_s: int = 8,
    conversation_id: str | None = None,
    model: str = DEFAULT_MUSIC_MODEL,
    out_dir: Path | None = None,
    download: bool = True,
    timeout: float = 600.0,
    interval: float = 3.0,
) -> dict[str, Any]:
    """调用 video__create_social_video 生成 8s/15s AI 卡点短视频并轮询下载。"""
    if length_s not in SOCIAL_VIDEO_LENGTHS:
        raise ConfigurationError(
            f"Invalid length_s {length_s!r}; expected 8 or 15."
        )

    conv = conversation_id or (clip.get("operation") or {}).get("conversation_id")
    tool_job_id = await client.send_tool_call(
        "video__create_social_video",
        {"clip_id": str(clip["id"]), "length_s": length_s},
        conversation_id=conv,
        model=model,
    )
    outcome = await run_job(client, tool_job_id)

    video_id: str | None = None
    video_url: str | None = None
    for tr in outcome.tool_returns:
        content = tr.get("content")
        if not isinstance(content, dict):
            continue
        vid = (
            content.get("music_video_id")
            or content.get("video_id")
            or content.get("job_id")
            or content.get("id")
        )
        vurl = content.get("video_url") or content.get("url")
        if vid and not video_id:
            video_id = str(vid)
        if vurl and not video_url:
            video_url = str(vurl)

    if not video_id and not video_url:
        detail = (
            "; ".join(str(f) for f in outcome.failures)
            or str(outcome.tool_returns)
            or outcome.text
            or "no details"
        )
        raise_generation_failure(
            f"video__create_social_video returned no job/video id: {detail}"
        )

    if not video_url and video_id:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st = await client.music_video_status(video_id)
            raw_nested = st.get("state") or st.get("data")
            nested: dict[str, Any] = raw_nested if isinstance(raw_nested, dict) else {}
            video_url = (
                st.get("final_video_url")
                or st.get("video_url")
                or st.get("url")
                or nested.get("final_video_url")
                or nested.get("video_url")
                or nested.get("url")
            )
            if video_url:
                break
            status = str(st.get("status") or nested.get("status") or "").lower()
            if status in ("complete", "completed", "success"):
                detail_obj = await client.get_music_video(video_id)
                video_url = (
                    detail_obj.get("video_url")
                    or detail_obj.get("final_video_url")
                    or detail_obj.get("url")
                )
                break
            if status in ("failed", "failure", "error", "cancelled"):
                err_msg = (
                    st.get("error")
                    or st.get("error_message")
                    or nested.get("error_message")
                    or st.get("message")
                    or st
                )
                raise_generation_failure(f"Social video generation failed: {err_msg}")
            await asyncio.sleep(interval)

    if not video_url:
        raise_generation_failure(
            f"Social video timed out or returned no video_url (video_id={video_id})."
        )

    out: dict[str, Any] = {
        "clip_id": str(clip["id"]),
        "length_s": length_s,
        "conversation_id": outcome.conversation_id or conv,
        "video_url": str(video_url),
    }
    if video_id:
        out["video_id"] = video_id
    if download:
        if out_dir is None:
            raise ConfigurationError("out_dir is required when download=True.")
        dest = out_dir / f"{clip_basename(clip)}_social_{length_s}s.mp4"
        out["files"] = [str(await client.download_url_to(str(video_url), dest))]
    return out
