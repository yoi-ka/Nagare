"""Google Flow Music（Lyria）异步 REST/SSE 客户端与生成编排。"""

from .client import DEFAULT_MUSIC_MODEL, FlowMusicClient
from .clips import (
    clip_metadata,
    clip_summary,
    download_clip,
    download_stems,
    find_stem_clip_ids,
    save_stems,
    update_clip_details,
)
from .edit import edit_plan, edit_song, parse_section, parse_time, trim_song
from .generate import format_duration, generate_chat, generate_direct, song_plan_args
from .ingredients import (
    delete_ingredient,
    ingredient_metadata,
    list_ingredients,
    save_ingredient,
    trim_ingredient,
    update_ingredient,
)
from .jobs import GenerationResult
from .uploads import upload_reference_audio, upload_reference_image
from .video import (
    SOCIAL_VIDEO_LENGTHS,
    VIDEO_PRESETS,
    create_social_video,
    create_template_video,
    music_video_metadata,
)

__all__ = [
    "DEFAULT_MUSIC_MODEL",
    "FlowMusicClient",
    "GenerationResult",
    "SOCIAL_VIDEO_LENGTHS",
    "VIDEO_PRESETS",
    "clip_metadata",
    "clip_summary",
    "create_social_video",
    "create_template_video",
    "delete_ingredient",
    "download_clip",
    "download_stems",
    "edit_plan",
    "edit_song",
    "find_stem_clip_ids",
    "format_duration",
    "generate_chat",
    "generate_direct",
    "ingredient_metadata",
    "list_ingredients",
    "music_video_metadata",
    "parse_section",
    "parse_time",
    "save_ingredient",
    "save_stems",
    "song_plan_args",
    "trim_ingredient",
    "trim_song",
    "update_clip_details",
    "update_ingredient",
    "upload_reference_audio",
    "upload_reference_image",
]
