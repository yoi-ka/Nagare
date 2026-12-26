"""MCP tools for Google Flow Music (Lyria) generation, editing, stems, and clips."""

from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from flow.schemas import is_media_uuid
from services import music_service

from .._texts import TOOL_DESCRIPTIONS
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
    resolve_audio_references,
    resolve_image_path,
    resolve_out_dir,
)

AudioFormat = Literal["wav", "m4a", "mp3", "both"]
IngredientKind = Literal["sound", "vocal", "stem", "lyrics"]
IngredientAction = Literal["list", "save", "update", "trim", "delete"]
VideoAction = Literal["template", "social", "quota", "list", "delete"]
VideoPreset = Literal["modern", "player", "simple"]
SocialVideoLength = Literal[8, 15]

MusicAudioFormatParam = Annotated[
    AudioFormat,
    Field(
        description="Audio format: 'mp3' (default), 'm4a', 'wav', or 'both' (wav + m4a, no mp3)."
    ),
]
MusicDownloadCoverParam = Annotated[
    bool, Field(description="Also download cover art (.jpg).")
]
MusicConversationParam = Annotated[
    str | None, Field(description="Existing conversation_id to continue iterating.")
]


@server.tool(
    name="generate_music",
    description=TOOL_DESCRIPTIONS["generate_music"],
)
@guarded
async def generate_music(
    prompt: str,
    model: str | None = None,
    lyrics: str | None = None,
    instrumental: bool = False,
    bpm: Annotated[int | None, Field(ge=50, le=200)] = None,
    duration: Annotated[
        str | None,
        Field(description="Target duration in seconds or m:ss (15s-5min)."),
    ] = None,
    seed: Annotated[int | None, Field(ge=0)] = None,
    reference_audio: Annotated[
        str | list[str] | None,
        Field(description="Up to 10 local audio paths and/or clip UUIDs."),
    ] = None,
    reference_image: str | None = None,
    remove_vocals: Annotated[
        bool,
        Field(
            description="Strip vocals from local reference_audio uploads (not clip UUIDs)."
        ),
    ] = False,
    direct: Annotated[
        bool,
        Field(
            description=(
                "Render directly without AI co-producer chat (default true; "
                "set false for conversational iteration)."
            )
        ),
    ] = True,
    count: Annotated[int, Field(ge=1, le=4)] = 1,
    title: str | None = None,
    conversation_id: MusicConversationParam = None,
    download: bool = True,
    audio_format: MusicAudioFormatParam = "mp3",
    download_cover: MusicDownloadCoverParam = False,
    out_dir: OutDirParam = None,
    profile: str = DEFAULT_PROFILE,
    wait: WaitParam = True,
) -> dict[str, Any]:
    """生成歌曲或续聊改歌，可选 Style 参数、多参考音频、参考图与自动下载。"""
    if not prompt.strip():
        return bad_param("Invalid Prompt", "prompt must not be empty.")
    clean_duration = duration.strip() if duration is not None else None
    if duration is not None and not clean_duration:
        return bad_param("Invalid Duration", "duration must not be blank.")
    if isinstance(dest := resolve_out_dir(out_dir), dict):
        return dest
    ref_audio_list: list[str] | None = None
    if reference_audio is not None:
        ref_audio_list, err = resolve_audio_references(reference_audio)
        if err is not None:
            return err
    if remove_vocals and (
        not ref_audio_list or all(is_media_uuid(x) for x in ref_audio_list)
    ):
        return bad_param(
            "Invalid remove_vocals",
            "remove_vocals=True requires at least one local file path in reference_audio.",
        )
    ref_image_path: str | None = None
    if reference_image is not None:
        ref_image_path, err = resolve_image_path(
            reference_image,
            title="Invalid Reference Image",
            label="Reference image path",
        )
        if err is not None:
            return err
    if (rl_err := await acquire_rate_limit("generate_music")) is not None:
        return rl_err
    resolved = resolve_and_validate_profile(profile)
    if isinstance(resolved, dict):
        return resolved
    log.info(
        "mcp.tool.generate_music",
        direct=direct,
        instrumental=instrumental,
        bpm=bpm,
        has_conv=bool(conversation_id),
        profile=resolved,
    )
    return await music_service.generate_music(
        prompt=prompt,
        model=model,
        lyrics=lyrics,
        instrumental=instrumental,
        bpm=bpm,
        duration=clean_duration,
        seed=seed,
        reference_audio=ref_audio_list,
        reference_image=ref_image_path,
        remove_vocals=remove_vocals,
        direct=direct,
        count=count,
        title=title,
        conversation_id=conversation_id,
        download=download,
        audio_format=audio_format,
        download_cover=download_cover,
        out_dir=dest,
        profile=resolved,
        wait=wait,
    )


@server.tool(
    name="edit_music",
    description=TOOL_DESCRIPTIONS["edit_music"],
)
@guarded
async def edit_music(
    action: Literal["cover", "extend", "replace", "trim"],
    clip_id: str,
    instruction: str | None = None,
    strength: Annotated[
        float | None,
        Field(ge=0.0, le=1.0, description="Prompt strength for 'cover' (0.0-1.0)."),
    ] = None,
    extend_seconds: Annotated[
        float | None,
        Field(gt=0.0, description="Seconds to extend (default 30)."),
    ] = None,
    extend_from: Annotated[
        float | None,
        Field(
            ge=0.0,
            description="Extend start in seconds; earlier than clip end auto-trims first.",
        ),
    ] = None,
    sections: Annotated[
        list[str] | None,
        Field(description="START-END time ranges like ['1:00-1:15'] (not section names)."),
    ] = None,
    title: Annotated[
        str | None,
        Field(description="Custom title (defaults to source title; trim appends ' (Trim)')."),
    ] = None,
    count: Annotated[
        int,
        Field(
            ge=1,
            le=4,
            description="Variations (1-4; upstream 'replace' returns 2 clips per call).",
        ),
    ] = 1,
    conversation_id: MusicConversationParam = None,
    model: str | None = None,
    download: bool = True,
    audio_format: MusicAudioFormatParam = "mp3",
    download_cover: MusicDownloadCoverParam = False,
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
    if action == "trim" and (not sections or len(sections) != 1):
        return bad_param(
            "Section Required",
            "action='trim' requires exactly one range in 'sections' (e.g. ['0:10-0:45']).",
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
        download_cover=download_cover,
        out_dir=dest,
        profile=resolved,
        wait=wait,
    )


@server.tool(
    name="music_stems",
    description=TOOL_DESCRIPTIONS["music_stems"],
)
@guarded
async def music_stems(
    clip_id: str,
    audio_format: MusicAudioFormatParam = "mp3",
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
        audio_format=audio_format,
        out_dir=dest,
        profile=resolved,
        wait=wait,
    )


@server.tool(
    name="music_clips",
    description=TOOL_DESCRIPTIONS["music_clips"],
)
@guarded
async def music_clips(
    action: Literal["list", "get", "download", "rename", "update", "delete"] = "list",
    clip_id: str | None = None,
    title: str | None = None,
    lyrics: str | None = None,
    clear_lyrics: bool = False,
    privacy: Literal["private", "unlisted", "public"] | None = None,
    cover_image: str | None = None,
    cover_prompt: str | None = None,
    limit: Annotated[int, Field(ge=1, le=100)] = 20,
    offset: Annotated[int, Field(ge=0)] = 0,
    audio_format: MusicAudioFormatParam = "mp3",
    download_cover: MusicDownloadCoverParam = False,
    out_dir: OutDirParam = None,
    confirm: bool = False,
    profile: str = DEFAULT_PROFILE,
) -> dict[str, Any]:
    """统一管理 Flow Music 歌曲（列表、详情、下载、重命名、编辑详情、删除）。"""
    clean_id = clip_id.strip() if clip_id and clip_id.strip() else None
    clean_title = title.strip() if title and title.strip() else None
    clean_cover_prompt = (
        cover_prompt.strip() if cover_prompt and cover_prompt.strip() else None
    )
    resolved_cover_image: str | None = None
    if action in ("get", "download", "rename", "update", "delete") and not clean_id:
        return bad_param("Clip Required", f"action={action!r} requires 'clip_id'.")
    if action == "rename" and not clean_title:
        return bad_param(
            "Title Required", "action='rename' requires a non-blank 'title'."
        )
    if action == "update":
        if cover_image is not None and clean_cover_prompt is not None:
            return bad_param(
                "Conflicting Cover Options",
                "Pass either 'cover_image' or 'cover_prompt', not both.",
            )
        if lyrics is not None and clear_lyrics:
            return bad_param(
                "Conflicting Lyrics Options",
                "Pass either 'lyrics' or 'clear_lyrics=True', not both.",
            )
        if not any(
            (
                clean_title,
                lyrics is not None,
                clear_lyrics,
                privacy,
                cover_image is not None,
                clean_cover_prompt,
            )
        ):
            return bad_param(
                "Update Fields Required",
                "action='update' requires at least one of title, lyrics, clear_lyrics, privacy, cover_image, or cover_prompt.",
            )
        if cover_image is not None:
            resolved_cover_image, err = resolve_image_path(
                cover_image, title="Invalid Cover Image", label="Cover image path"
            )
            if err is not None:
                return err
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
        lyrics=lyrics,
        clear_lyrics=clear_lyrics,
        privacy=privacy,
        cover_image=resolved_cover_image,
        cover_prompt=clean_cover_prompt,
        limit=limit,
        offset=offset,
        audio_format=audio_format,
        download_cover=download_cover,
        out_dir=dest,
        profile=resolved,
    )


@server.tool(
    name="music_ingredients",
    description=TOOL_DESCRIPTIONS["music_ingredients"],
)
@guarded
async def music_ingredients(
    action: IngredientAction = "list",
    kind: IngredientKind | None = None,
    ingredient_id: str | None = None,
    clip_id: str | None = None,
    audio_path: str | None = None,
    remove_vocals: Annotated[
        bool, Field(description="Strip vocals when saving from local audio_path.")
    ] = False,
    title: str | None = None,
    lyrics: str | None = None,
    section: Annotated[
        str | None, Field(description="START-END range for trim, e.g. '0:05-0:20'.")
    ] = None,
    confirm: bool = False,
    profile: str = DEFAULT_PROFILE,
) -> dict[str, Any]:
    """统一管理 Flow Music 素材库（Sound / Vocal / Stem / Lyrics）。"""
    clean_id = ingredient_id.strip() if ingredient_id and ingredient_id.strip() else None
    clean_clip_id = clip_id.strip() if clip_id and clip_id.strip() else None
    clean_title = title.strip() if title and title.strip() else None
    clean_section = section.strip() if section and section.strip() else None
    resolved_audio_path: str | None = None

    if remove_vocals and (action != "save" or audio_path is None):
        return bad_param(
            "Invalid remove_vocals",
            "remove_vocals=True requires action='save' with 'audio_path'.",
        )

    if action == "save":
        if kind is None:
            return bad_param("Kind Required", "action='save' requires 'kind'.")
        if kind == "lyrics":
            if not clean_title or not lyrics or not lyrics.strip():
                return bad_param(
                    "Lyrics Fields Required",
                    "Saving a lyrics ingredient requires 'title' and 'lyrics'.",
                )
            if audio_path is not None:
                return bad_param(
                    "Invalid Audio Path",
                    "audio_path is not supported for kind='lyrics'.",
                )
        else:
            if bool(clean_clip_id) == (audio_path is not None):
                return bad_param(
                    "Audio Source Required",
                    "Saving an audio ingredient requires exactly one of 'clip_id' or 'audio_path'.",
                )
            if lyrics is not None:
                return bad_param(
                    "Invalid Lyrics", "lyrics is only supported for kind='lyrics'."
                )
            if audio_path is not None:
                candidate = Path(audio_path.strip()).expanduser().resolve()
                if not candidate.is_file():
                    return bad_param(
                        "Invalid Audio Path",
                        f"Audio path '{audio_path}' does not exist or is not a file.",
                    )
                resolved_audio_path = str(candidate)
    elif action == "update":
        if kind is None or not clean_id:
            return bad_param(
                "Ingredient Required",
                "action='update' requires 'kind' and 'ingredient_id'.",
            )
        if kind == "lyrics":
            if clean_title is None and lyrics is None:
                return bad_param(
                    "Update Fields Required",
                    "Updating a lyrics ingredient requires 'title' and/or 'lyrics'.",
                )
        else:
            if lyrics is not None:
                return bad_param(
                    "Invalid Lyrics", "lyrics is only supported for kind='lyrics'."
                )
            if not clean_title:
                return bad_param(
                    "Title Required",
                    "Updating an audio ingredient requires a non-blank 'title'.",
                )
    elif action == "trim":
        if kind == "lyrics":
            return bad_param(
                "Invalid Kind",
                "trim is only supported for audio ingredients (sound, vocal, stem).",
            )
        if not clean_id or not clean_section:
            return bad_param(
                "Trim Fields Required",
                "action='trim' requires 'ingredient_id' and 'section' (e.g. '0:05-0:20').",
            )
    elif action == "delete":
        if kind is None or not clean_id:
            return bad_param(
                "Ingredient Required",
                "action='delete' requires 'kind' and 'ingredient_id'.",
            )
        if not confirm:
            return confirmation_required(
                detail=(
                    f"Deleting Flow Music {kind} ingredient {clean_id!r} removes it from your library. "
                    "Call with confirm=True to confirm deletion."
                ),
                remediation_hint=(
                    "Call music_ingredients with action='delete' and confirm=True to confirm."
                ),
            )

    resolved = resolve_and_validate_profile(profile)
    if isinstance(resolved, dict):
        return resolved
    log.info(
        "mcp.tool.music_ingredients",
        action=action,
        kind=kind,
        ingredient_id=clean_id,
        profile=resolved,
    )
    return await music_service.manage_ingredients(
        action=action,
        kind=kind,
        ingredient_id=clean_id,
        clip_id=clean_clip_id,
        audio_path=resolved_audio_path,
        remove_vocals=remove_vocals,
        title=clean_title,
        lyrics=lyrics,
        section=clean_section,
        profile=resolved,
    )


@server.tool(
    name="music_video",
    description=TOOL_DESCRIPTIONS["music_video"],
)
@guarded
async def music_video(
    action: VideoAction = "template",
    clip_id: str | None = None,
    video_id: str | None = None,
    preset: VideoPreset = "modern",
    length_s: SocialVideoLength = 8,
    conversation_id: MusicConversationParam = None,
    model: str | None = None,
    download: Annotated[
        bool, Field(description="Download generated video locally (default true).")
    ] = True,
    out_dir: OutDirParam = None,
    confirm: bool = False,
    profile: str = DEFAULT_PROFILE,
    wait: WaitParam = True,
) -> dict[str, Any]:
    """创建或管理 Flow Music 短视频（模板视频与 8s/15s AI 卡点 Social video）。"""
    clean_clip_id = clip_id.strip() if clip_id and clip_id.strip() else None
    clean_video_id = video_id.strip() if video_id and video_id.strip() else None
    dest = None

    if action in ("template", "social"):
        if not clean_clip_id:
            return bad_param("Clip Required", f"action={action!r} requires 'clip_id'.")
        if isinstance(dest := resolve_out_dir(out_dir), dict):
            return dest
        if (rl_err := await acquire_rate_limit("music_video")) is not None:
            return rl_err
    elif action == "delete":
        if not clean_video_id:
            return bad_param("Video Required", "action='delete' requires 'video_id'.")
        if not confirm:
            return confirmation_required(
                detail=(
                    f"Deleting Flow Music video {clean_video_id!r} removes it from your library. "
                    "Call with confirm=True to confirm deletion."
                ),
                remediation_hint=(
                    "Call music_video with action='delete' and confirm=True to confirm."
                ),
            )

    resolved = resolve_and_validate_profile(profile)
    if isinstance(resolved, dict):
        return resolved
    log.info(
        "mcp.tool.music_video",
        action=action,
        clip_id=clean_clip_id,
        video_id=clean_video_id,
        profile=resolved,
    )
    return await music_service.manage_music_video(
        action=action,
        clip_id=clean_clip_id,
        video_id=clean_video_id,
        preset=preset,
        length_s=length_s,
        conversation_id=conversation_id,
        model=model,
        download=download,
        out_dir=dest,
        profile=resolved,
        wait=wait,
    )
