"""MCP tools for Google Flow Music (Lyria) generation, editing, stems, and clips."""

from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from services import music_service

from ..server import server
from ._common import (
    DEFAULT_PROFILE,
    OutDirParam,
    WaitParam,
    acquire_rate_limit,
    bad_param,
    confirmation_required,
    guarded,
    log,
    resolve_and_validate_profile,
    resolve_out_dir,
)

AudioFormat = Literal["wav", "m4a", "both"]


@server.tool(
    name="generate_music",
    description=(
        "Generate music via Google Flow Music (Lyria 4 default). "
        "Supports lyrics, instrumental mode, local reference_audio upload, direct=True (bypass AI co-producer), "
        "and conversation_id to continue iterating on a song."
    ),
)
@guarded
async def generate_music(
    prompt: str,
    model: str | None = None,
    lyrics: str | None = None,
    instrumental: bool = False,
    reference_audio: str | None = None,
    remove_vocals: bool = False,
    direct: bool = False,
    count: Annotated[int, Field(ge=1, le=4)] = 1,
    title: str | None = None,
    conversation_id: str | None = None,
    download: bool = True,
    audio_format: AudioFormat = "wav",
    cover: bool = False,
    out_dir: OutDirParam = None,
    profile: str = DEFAULT_PROFILE,
    wait: WaitParam = True,
) -> dict[str, Any]:
    """生成歌曲或续聊改歌，可选自动下载音频与封面到输出目录。"""
    if not prompt.strip():
        return bad_param("Invalid Prompt", "prompt must not be empty.")
    if isinstance(dest := resolve_out_dir(out_dir), dict):
        return dest
    ref_path: str | None = None
    if reference_audio is not None:
        candidate = Path(reference_audio).expanduser().resolve()
        if not candidate.is_file():
            return bad_param(
                "Invalid Reference Audio",
                f"Reference audio path '{reference_audio}' does not exist or is not a file.",
            )
        ref_path = str(candidate)
    if (rl_err := await acquire_rate_limit("generate_music")) is not None:
        return rl_err
    resolved = resolve_and_validate_profile(profile)
    if isinstance(resolved, dict):
        return resolved
    log.info(
        "mcp.tool.generate_music",
        direct=direct,
        instrumental=instrumental,
        has_conv=bool(conversation_id),
        profile=resolved,
    )
    return await music_service.generate_music(
        prompt=prompt,
        model=model,
        lyrics=lyrics,
        instrumental=instrumental,
        reference_audio=ref_path,
        remove_vocals=remove_vocals,
        direct=direct,
        count=count,
        title=title,
        conversation_id=conversation_id,
        download=download,
        audio_format=audio_format,
        cover=cover,
        out_dir=dest,
        profile=resolved,
        wait=wait,
    )


@server.tool(
    name="edit_music",
    description=(
        "Edit an existing Flow Music clip with Lyria 4: action='cover' | 'extend' | 'replace'. "
        "Creates a new clip and keeps the original."
    ),
)
@guarded
async def edit_music(
    action: Literal["cover", "extend", "replace"],
    clip_id: str,
    instruction: str | None = None,
    strength: Annotated[float | None, Field(ge=0.0, le=1.0)] = None,
    extend_seconds: Annotated[float | None, Field(gt=0.0)] = None,
    extend_from: Annotated[float | None, Field(ge=0.0)] = None,
    sections: list[str] | None = None,
    title: str | None = None,
    count: Annotated[int, Field(ge=1, le=4)] = 1,
    conversation_id: str | None = None,
    model: str | None = None,
    download: bool = True,
    audio_format: AudioFormat = "wav",
    cover: bool = False,
    out_dir: OutDirParam = None,
    profile: str = DEFAULT_PROFILE,
    wait: WaitParam = True,
) -> dict[str, Any]:
    """对已有歌曲执行 Lyria 4 翻唱改风格、续写或局部片段重做。"""
    if not clip_id.strip():
        return bad_param("Invalid Clip Id", "clip_id must not be empty.")
    if action == "replace" and not sections:
        return bad_param(
            "Sections Required",
            "action='replace' requires 'sections' (e.g. ['0:45-1:05']).",
        )
    if isinstance(dest := resolve_out_dir(out_dir), dict):
        return dest
    if (rl_err := await acquire_rate_limit("edit_music")) is not None:
        return rl_err
    resolved = resolve_and_validate_profile(profile)
    if isinstance(resolved, dict):
        return resolved
    log.info("mcp.tool.edit_music", action=action, clip_id=clip_id, profile=resolved)
    return await music_service.edit_music(
        action=action,
        clip_id=clip_id.strip(),
        instruction=instruction,
        strength=strength,
        extend_seconds=extend_seconds,
        extend_from=extend_from,
        sections=sections,
        title=title,
        count=count,
        conversation_id=conversation_id,
        model=model,
        download=download,
        audio_format=audio_format,
        cover=cover,
        out_dir=dest,
        profile=resolved,
        wait=wait,
    )


@server.tool(
    name="music_stems",
    description=(
        "Split a Flow Music clip into stems (vocals, drums, bass, other) and save them locally."
    ),
)
@guarded
async def music_stems(
    clip_id: str,
    out_dir: OutDirParam = None,
    profile: str = DEFAULT_PROFILE,
    wait: WaitParam = True,
) -> dict[str, Any]:
    """分离歌曲四轨音色并保存到输出目录。"""
    if not clip_id.strip():
        return bad_param("Invalid Clip Id", "clip_id must not be empty.")
    if isinstance(dest := resolve_out_dir(out_dir), dict):
        return dest
    if (rl_err := await acquire_rate_limit("music_stems")) is not None:
        return rl_err
    resolved = resolve_and_validate_profile(profile)
    if isinstance(resolved, dict):
        return resolved
    log.info("mcp.tool.music_stems", clip_id=clip_id, profile=resolved)
    return await music_service.split_stems(
        clip_id=clip_id.strip(),
        out_dir=dest,
        profile=resolved,
        wait=wait,
    )


@server.tool(
    name="music_clips",
    description=(
        "Manage Flow Music clips: action='list' | 'get' | 'download' | 'rename' | 'delete'. "
        "'rename' requires clip_id and title; 'delete' requires clip_id and confirm=True."
    ),
)
@guarded
async def music_clips(
    action: Literal["list", "get", "download", "rename", "delete"] = "list",
    clip_id: str | None = None,
    title: str | None = None,
    limit: Annotated[int, Field(ge=1, le=100)] = 20,
    offset: Annotated[int, Field(ge=0)] = 0,
    audio_format: AudioFormat = "wav",
    cover: bool = False,
    out_dir: OutDirParam = None,
    confirm: bool = False,
    profile: str = DEFAULT_PROFILE,
) -> dict[str, Any]:
    """统一管理 Flow Music 歌曲（列表、详情、下载、重命名、删除）。"""
    clean_id = clip_id.strip() if clip_id and clip_id.strip() else None
    clean_title = title.strip() if title and title.strip() else None
    if action in ("get", "download", "rename", "delete") and not clean_id:
        return bad_param("Clip Required", f"action={action!r} requires 'clip_id'.")
    if action == "rename" and not clean_title:
        return bad_param(
            "Title Required", "action='rename' requires a non-blank 'title'."
        )
    if action == "delete" and not confirm:
        return confirmation_required(
            detail=(
                f"Deleting Flow Music clip {clean_id!r} removes it from your library. "
                "Call with confirm=True to confirm deletion."
            ),
            remediation_hint=(
                "Call music_clips with action='delete' and confirm=True to confirm."
            ),
        )
    if isinstance(dest := resolve_out_dir(out_dir), dict):
        return dest
    resolved = resolve_and_validate_profile(profile)
    if isinstance(resolved, dict):
        return resolved
    log.info(
        "mcp.tool.music_clips", action=action, clip_id=clean_id, profile=resolved
    )
    return await music_service.manage_clips(
        action=action,
        clip_id=clean_id,
        title=clean_title,
        limit=limit,
        offset=offset,
        audio_format=audio_format,
        cover=cover,
        out_dir=dest,
        profile=resolved,
    )
