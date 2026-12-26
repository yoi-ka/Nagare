"""集中维护面向 LLM 的 MCP 静态文案（instructions、工具描述、共用参数与资源描述）。"""

SERVER_INSTRUCTIONS = """\
Discovery: call `list_models` (incl. `music_models`), `character(action="voices")`, `project(action="list")`, and `music_clips(action="list")` / `music_ingredients(action="list")` before generating — do not guess values.
Output paths: omit `out_file`/`out_dir` by default; if set, keep them inside the configured output directory.
Projects: pass name or UUID (duplicates error with candidates; generation creates missing names, other tools require existing). Omit to reuse default or most recent (`project_auto_reused: true`).
Credits & limits: Flow and Flow Music are separate credit pools logged in `nagare://credits/history` (`total_spent_by_pool`; Flow Music deductions may settle with a brief async delay). `get_credits` includes `music_credits` when signed in. Caller `max_credits` can only tighten config. Rate limit: 8 tokens, refills 1 per 20s.
Workflows:
- Character-consistent video: generate keyframes with `generate_image`, then animate with `generate_video(mode="i2v")`.
- Music: `generate_music` defaults to direct rendering (`direct=true`) and `mp3`; set `direct=false` for AI co-producer chat.
- Async (`wait=false`): `tasks/get` and `tasks/cancel` are MCP JSON-RPC methods, not tools; keep `wait=true` unless your client supports them.\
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
        "Includes music_models when signed in (music_models omits prices)."
    ),
    "get_credits": (
        "Read credit balance for one profile or all_profiles=true. Set refresh=true "
        "to renew an expired session. Use history_limit>0 or since/until (YYYY-MM-DD "
        "or ISO timestamp) to include local spend records, or history_only=true to "
        "read only the ledger without opening a browser. spend_history aggregates "
        "by credit_pool ('flow' vs 'music'). Includes music_credits when Flow Music is signed in."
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
        "Generate a Flow Music track (Lyria 4, direct=true and mp3 default; "
        "set direct=false for AI co-producer chat, with conversation_id to iterate). "
        "Supports lyrics, style controls, count (1-4 in direct mode), up to 10 "
        "reference_audio items, and reference_image. Note: direct=false chat "
        "iteration may merge lyrics section tags (e.g. [Chorus])."
    ),
    "edit_music": (
        "Edit a Flow Music clip: action='cover' | 'extend' | 'replace' | 'trim' "
        "(mp3 default). Preserves source title by default ('trim' appends ' (Trim)'). "
        "'replace'/'trim' take START-END sections (trim takes one); upstream 'replace' "
        "returns 2 clips per call and edits may merge lyrics tags."
    ),
    "music_stems": (
        "Split a Flow Music clip into 4 stems (vocals, drums, bass, other) and save "
        "locally (mp3 default). Note: upstream also creates 4 stem clips and 4 stem "
        "ingredients (delete both when cleaning up)."
    ),
    "music_clips": (
        "Manage Flow Music clips: action='list' | 'get' | 'download' | 'rename' | "
        "'update' | 'delete'. 'list' returns summaries with has_more; 'get' returns "
        "full prompt and lyrics; 'rename' needs clip_id + title; 'update' edits title, "
        "lyrics/clear_lyrics, privacy, or cover; 'delete' needs confirm=True."
    ),
    "music_ingredients": (
        "Manage Flow Music ingredients (sound/vocal/stem/lyrics): action='list' | "
        "'save' | 'update' | 'trim' | 'delete'. Audio 'save' takes clip_id or "
        "audio_path and returns clip_id for generate_music(reference_audio); lyrics "
        "'save' needs title + lyrics. 'trim' replaces the internal clip_id in place "
        "(old clip remains in music_clips); 'delete' needs confirm=True."
    ),
    "music_video": (
        "Create or manage Flow Music short videos: action='template' | 'social' | "
        "'quota' | 'list' | 'delete'. Returns downloaded paths in 'files'. "
        "'template' renders clip_id with preset; 'social' creates an 8s/15s AI video "
        "(uses social quota; actual duration may run slightly longer); 'list' shows "
        "AI videos only (not 'template'); 'delete' needs confirm=True."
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
    "credits_history": "Recent local Flow and Flow Music credit spend records; local only.",
}
