"""集中维护面向 LLM 的 MCP 静态文案（instructions、工具描述、共用参数与资源描述）。"""

SERVER_INSTRUCTIONS = """\
Discovery: call `list_models` for `model`/`resolution`/`duration`, `character(action="voices")` for `voice`, and `project(action="list")` for projects before calling generate tools — do not guess values.
Output paths: leave `out_file` and `out_dir` unset by default and read the returned local paths; if set, paths must stay inside the configured output directory (no external absolute paths).
Projects: pass `project` as a project name or UUID (duplicate names error with candidate UUIDs; generation tools create missing names, while other tools require an existing project). Omitting `project` reuses the configured default project or the most recently active Flow project (marked `project_auto_reused: true` with `project_name`; creates one only if none exist).
Credits & limits: Flow generate/upscale/edit tools return `credits_spent` and `credits_remaining` and append to a local monthly ledger (`nagare://credits/history`); configured `max_credits` is a hard ceiling that caller `max_credits` can only tighten. Generation rate limit: token bucket of capacity 8 (refills 1 token every 20s).
Workflows:
- Character-consistent video: prefer two steps — generate and inspect keyframes with `generate_image`, then animate with `generate_video(mode="i2v")`.
- Async (`wait=false`): `tasks/get` and `tasks/cancel` are MCP JSON-RPC protocol methods (`io.modelcontextprotocol/tasks` extension), not MCP tools; keep default `wait=true` unless your client natively supports them.\
"""

_ENTITIES_BASE = (
    "Character entity IDs to attach; pair with display names at the same index "
    "in reference_entity_names."
)

PARAM_DESCRIPTIONS: dict[str, str] = {
    "out_dir": "Optional output directory inside the configured output directory.",
    "out_file": "Optional output file path inside the configured output directory.",
    "project": (
        "Flow project name or UUID. Omit to use configured default or recent project."
    ),
    "existing_project": "Existing Flow project name or UUID.",
    "wait": (
        "Block until done (default true); false runs in background "
        "(needs MCP tasks extension)."
    ),
    "image_entities": _ENTITIES_BASE,
    "video_entities": f"{_ENTITIES_BASE} Requires mode='r2v'.",
    "entity_names": "Display names matching reference_entities by index.",
}

TOOL_DESCRIPTIONS: dict[str, str] = {
    # system
    "list_models": (
        "List available image, video, and upscaler models (defaults, aspects, "
        "reference caps, durations, resolutions, thinking levels, credit costs). "
        "Includes music_models when Flow Music is signed in."
    ),
    "get_credits": (
        "Read credit balance for one profile or all_profiles=true. Set refresh=true "
        "to renew an expired session. Use history_limit>0 or since/until (YYYY-MM-DD "
        "or ISO timestamp) to include local spend records, or history_only=true to "
        "read only the ledger without opening a browser. Includes music_credits when "
        "Flow Music is signed in."
    ),
    "auth_status": (
        "Non-interactive session health check. Returns status='authenticated' when "
        "valid, otherwise isError=true. Includes Flow Music auth state under 'music'."
    ),
    "project": (
        "Manage Flow projects: action='list' | 'create' | 'rename' | 'delete'. "
        "'rename' requires project and title; "
        "'delete' requires project and confirm=True."
    ),
    # image
    "generate_image": (
        "Generate 1-4 images (defaults to account's default model; see list_models). "
        "Supports @AssetName mentions, reference_images (local paths or same-project "
        "UUIDs), and reference_entities + reference_entity_names. "
        "Run serially to avoid Flow timeouts/throttling."
    ),
    "upscale_image": (
        "Upscale a Flow image by media_id to '2k' or '4k' (4k requires Ultra; credit-free)."
    ),
    "image_svg": (
        "Generate a layered editable-text SVG or download an existing one by media_id "
        "(provide exactly one of prompt or media_id)."
    ),
    "image_layers": (
        "Decompose a local image file or Flow image UUID into separated raster layers. "
        "Run serially to avoid Flow timeouts/throttling."
    ),
    # video
    "generate_video": (
        "Generate a video (mode: t2v/i2v/r2v; aspect: 9:16/16:9). "
        "i2v uses initial_frame/end_frame; r2v uses reference_images or "
        "reference_entities + reference_entity_names. "
        "In i2v, avoid @Name mentions and describe visual traits directly. "
        "Set max_credits to cap billed quote."
    ),
    "upscale_video": (
        "Upscale or export a Flow video by media_id to '4k' (Ultra; spends credits), "
        "'1080p', '720p', or '270p' (GIF). Set max_credits to cap billed quote. "
        "Match upsampler to the source video's model family (do not apply Veo 3.1 "
        "upsamplers to Omni 1.2 Flash outputs)."
    ),
    "extend_video": (
        "Extend a local video or Flow clip UUID by 3-10s, with optional 0-3 "
        "reference_images, aspect (9:16/16:9), and max_credits cap. "
        "Clip UUIDs require project."
    ),
    "edit_video": (
        "Edit a local video or Flow clip UUID with a prompt, optional 0-5 "
        "reference_images, aspect (16:9/9:16), resolution (360p/720p), and "
        "max_credits cap. Clip UUIDs require project."
    ),
    # music
    "generate_music": (
        "Generate music via Google Flow Music (Lyria 4 default). Supports lyrics, "
        "instrumental mode, local reference_audio upload, direct=True (bypass AI "
        "co-producer), and conversation_id to continue iterating on a song."
    ),
    "edit_music": (
        "Edit an existing Flow Music clip with Lyria 4: action='cover' | 'extend' | "
        "'replace'. Creates a new clip and keeps the original."
    ),
    "music_stems": (
        "Split a Flow Music clip into stems (vocals, drums, bass, other) and save "
        "them locally."
    ),
    "music_clips": (
        "Manage Flow Music clips: action='list' | 'get' | 'download' | 'rename' | "
        "'delete'. 'rename' requires clip_id and title; 'delete' requires clip_id "
        "and confirm=True."
    ),
    # character & media
    "character": (
        "Manage Flow characters: action='list' | 'voices' | 'show' | 'create'. "
        "'list' needs project; 'show' needs project + (entity_id or name); 'create' "
        "needs project, name, and portrait image (local path or same-project UUID)."
    ),
    "media": (
        "Manage Flow media items: action='download' | 'trash' | 'restore'. "
        "'trash' hides an item (recoverable via 'restore') and requires confirm=True."
    ),
}

RESOURCE_DESCRIPTIONS: dict[str, str] = {
    "mcp_guide": "Usage guide for Nagare MCP tools.",
    "capabilities": "Server capability matrix (yes/no/partial/unknown); local only.",
    "credits_history": "Recent local Flow credit spend records; local only.",
}
