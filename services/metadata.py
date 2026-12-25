from typing import Any, Literal

from flow.schemas import (
    IMAGE_MODEL_LABELS,
    VIDEO_MODEL_LABELS,
    ImageModel,
    ImageModelSpec,
    ModelCatalog,
    VideoModel,
    VideoModelSpec,
    VideoTier,
    duration_choices_for,
    image_aspect_choices,
    image_reference_cap_for,
    max_duration_for,
    video_aspect_choices,
    video_reference_cap_for,
)

Value = Literal["yes", "no", "partial", "unknown"]
Entry = tuple[Value, str]

SCHEMA_VERSION = 1

GENERATE_IMAGE = "generate.image"
GENERATE_VIDEO = "generate.video"
GENERATE_MUSIC = "generate.music"
SUBMIT_NO_WAIT = "submit.no_wait"
UPLOAD = "upload"

_VIDEO_CLI_ASPECTS: tuple[str, ...] = ("9:16", "16:9")

_IMAGE_NOTE = (
    "Supports text-to-image, image-to-image from local files "
    "(with @Character mentions), and same-project image references."
)
_VIDEO_NOTE = (
    "Supports text-to-video, image-to-video from a local initial frame, "
    "reference-to-video, single-clip edit, and single-segment extend."
)
_MUSIC_NOTE = (
    "Supports Lyria generation (co-producer and direct), cover/extend/replace/trim edits, "
    "stem splitting, reusable ingredients, and short videos via flowmusic.app."
)
_CREDIT_CAP_NOTE = "Billed video operations support max_credits pre-submit quote caps."
_UPLOAD_NOTE = (
    "Generate tools upload local reference paths automatically; "
    "uploaded IDs work as references in the same project."
)
_NO_SPEND = "No-spend mode (NAGARE_NO_SPEND): generate tools are not registered."

_FIXED: dict[str, Entry] = {
    SUBMIT_NO_WAIT: (
        "partial",
        "wait=false on generate tools returns a task id polled via tasks/get.",
    ),
    "status": ("partial", "tasks/get reports a wait=false task."),
    "wait": (
        "partial",
        "tasks/get returns the result once a wait=false task finishes.",
    ),
    "download": (
        "partial",
        "Generation tools download on completion; media(action='download') recovers failed Flow clips and music_clips(action='download') downloads Flow Music clips.",
    ),
    "abort.local": (
        "partial",
        "tasks/cancel aborts a queued wait=false job; accepted generations may still be charged.",
    ),
    "cancel.server": ("no", "Nagare cannot cancel a generation Flow already accepted."),
    "idempotent_submit": (
        "no",
        "A retried submit is a new generation and may be charged again.",
    ),
    "reconcile": ("no", "No per-id reconcile tool."),
    "credits.balance": (
        "partial",
        "get_credits reads Flow credit balance and Flow Music music_credits (plus local spend ledger).",
    ),
}


def build_catalog() -> dict[str, Any]:
    """组装图像与视频模型及宽高比目录。"""
    image_models = [
        {
            "name": IMAGE_MODEL_LABELS[m],
            "ref_cap": image_reference_cap_for(m),
            "default": m is ImageModel.BELUGA_THINKING_MED,
        }
        for m in ImageModel
    ]
    image_aspects = [
        {"ratio": ratio, "wire": wire}
        for ratio, wire in image_aspect_choices().items()
    ]
    video_models = [
        {
            "name": VIDEO_MODEL_LABELS[m],
            "default": m is VideoModel.OMNI_1_2_FLASH,
            "ref_cap": video_reference_cap_for(m),
            "max_duration": max_duration_for(m),
            "durations": list(duration_choices_for(m)),
        }
        for m in VideoModel
    ]
    video_aspects = [
        {"ratio": ratio, "wire": wire}
        for ratio, wire in video_aspect_choices().items()
        if ratio in _VIDEO_CLI_ASPECTS
    ]
    return {
        "source": "static",
        "image": {
            "default": IMAGE_MODEL_LABELS[ImageModel.BELUGA_THINKING_MED],
            "models": image_models,
            "aspects": image_aspects,
        },
        "video": {
            "default": VIDEO_MODEL_LABELS[VideoModel.OMNI_1_2_FLASH],
            "models": video_models,
            "aspects": video_aspects,
            "tiers": [t.value for t in VideoTier],
        },
    }


def _live_image_entry(
    spec: ImageModelSpec, *, tier: int | None = None
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "name": spec.label,
        "enabled": spec.enabled,
        "default": spec.is_default,
        "ref_cap": spec.ref_cap,
        "resolutions": list(spec.resolutions),
        "thinking_levels": list(spec.thinking_levels),
        "default_thinking_level": spec.default_thinking_level,
        "credits": {str(k): v for k, v in spec.tier_credits.items()},
    }
    if tier is not None:
        tier_cost = spec.tier_credits.get(tier)
        entry["available"] = spec.enabled and (
            tier_cost is not None if spec.tier_credits else True
        )
        entry["account_credits"] = tier_cost
    else:
        entry["available"] = spec.enabled
    return entry


def _live_video_entry(
    spec: VideoModelSpec, *, tier: int | None = None
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "name": spec.label,
        "enabled": spec.enabled,
        "default": spec.is_default,
        "modes": list(spec.modes),
        "ref_cap": spec.ref_cap,
        "durations": list(spec.durations),
        "max_duration": max(spec.durations) if spec.durations else None,
        "resolutions": list(spec.resolutions),
        "variant_count": len(spec.variants),
    }
    if tier is not None:
        tier_variants = [
            v for v in spec.variants if v.tier_credits.get(tier) is not None
        ]
        entry["available"] = spec.enabled and (
            bool(tier_variants) if spec.variants else True
        )
        entry["available_resolutions"] = list(
            dict.fromkeys(v.resolution for v in tier_variants if v.resolution)
        )
    else:
        entry["available"] = spec.enabled
    return entry


def build_catalog_from_live(
    catalog: ModelCatalog, *, tier: int | None = None
) -> dict[str, Any]:
    """将实时解析的 ``HTrJv`` 目录格式化为对外输出结构。"""
    image_aspects = [
        {"ratio": ratio, "wire": wire}
        for ratio, wire in image_aspect_choices().items()
    ]
    video_aspects = [
        {"ratio": ratio, "wire": wire}
        for ratio, wire in video_aspect_choices().items()
        if ratio in _VIDEO_CLI_ASPECTS
    ]
    default_image = (
        catalog.find_image_model(catalog.default_image_family)
        if catalog.default_image_family
        else None
    )
    default_video = (
        catalog.find_video_model(catalog.default_video_family)
        if catalog.default_video_family
        else None
    )
    return {
        "source": catalog.source,
        "account_tier": tier,
        "image": {
            "default": (
                default_image.label
                if default_image is not None
                else catalog.default_image_family
            ),
            "models": [_live_image_entry(m, tier=tier) for m in catalog.image_models],
            "upsamplers": [
                _live_image_entry(m, tier=tier) for m in catalog.image_upsamplers
            ],
            "aspects": image_aspects,
        },
        "video": {
            "default": (
                default_video.label
                if default_video is not None
                else catalog.default_video_family
            ),
            "models": [_live_video_entry(m, tier=tier) for m in catalog.video_models],
            "upsamplers": [
                _live_video_entry(m, tier=tier) for m in catalog.video_upsamplers
            ],
            "aspects": video_aspects,
            "tiers": [t.value for t in VideoTier],
        },
    }


def build_capabilities(*, no_spend: bool = False) -> dict[str, Any]:
    """生成给定 no_spend 状态下的能力矩阵。"""
    entries: dict[str, Entry] = {
        GENERATE_IMAGE: ("partial", _IMAGE_NOTE),
        GENERATE_VIDEO: ("partial", f"{_VIDEO_NOTE} {_CREDIT_CAP_NOTE}"),
        GENERATE_MUSIC: ("partial", _MUSIC_NOTE),
        **_FIXED,
    }
    entries[UPLOAD] = ("partial", _UPLOAD_NOTE)
    if no_spend:
        for key in (GENERATE_IMAGE, GENERATE_VIDEO, GENERATE_MUSIC, SUBMIT_NO_WAIT):
            entries[key] = ("no", _NO_SPEND)
    order = (
        GENERATE_IMAGE,
        GENERATE_VIDEO,
        GENERATE_MUSIC,
        SUBMIT_NO_WAIT,
        "status",
        "wait",
        "download",
    )
    keys = [*order, UPLOAD, *(k for k in _FIXED if k not in order)]
    return {
        "schema": SCHEMA_VERSION,
        "adapter": "flow-browser",
        "host": "flow.google.com",
        "capabilities": {key: entries[key][0] for key in keys},
        "notes": {key: entries[key][1] for key in keys},
    }


def current_capabilities(*, no_spend: bool = False) -> dict[str, Any]:
    return build_capabilities(no_spend=no_spend)
