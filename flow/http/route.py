"""直连路由判定与浏览器可见性规划。"""

from dataclasses import dataclass
from typing import Literal

from core import ConfigurationError, FlowApiError

from ..protocol import MediaRecordInfo
from ..schemas import (
    EDIT_DEFAULT_MODEL,
    EditVideoRequest,
    GenerateVideoRequest,
    ImageModel,
    ModelCatalog,
    TargetResolution,
    VideoAspect,
    VideoMode,
    VideoModel,
    VideoVariantSpec,
)
from .submit_policy import (
    BrowserVisibility,
    VisibilitySetting,
)

__all__ = [
    "IMAGE_WIRE_MODELS",
    "ImageUpscaleTarget",
    "VALID_VIDEO_SCALES",
    "VideoEditTarget",
    "VideoExtendTarget",
    "VideoUpscaleTarget",
    "VideoWireTarget",
    "plan_visibility",
    "resolve_image_upscale_target",
    "resolve_image_wire_model",
    "resolve_video_edit_target",
    "resolve_video_extend_target",
    "resolve_video_target",
    "resolve_video_upscale_target",
]


@dataclass(frozen=True)
class VideoWireTarget:
    wire_key: str
    aspect_slot: int
    rpcid: str
    resolution: str | None = None
    resolution_enum: int | None = None
    duration: int | None = None
    unit_credits: int | None = None


@dataclass(frozen=True)
class VideoExtendTarget:
    wire_key: str
    aspect_slot: int
    duration: int
    resolution: str | None = None
    resolution_enum: int | None = None
    unit_credits: int | None = None


@dataclass(frozen=True)
class VideoEditTarget:
    wire_key: str
    aspect_slot: int
    resolution: str | None = None
    resolution_enum: int | None = None
    max_duration_s: int = 15
    unit_credits: int | None = None


_VIDEO_ASPECT_SLOTS: dict[VideoAspect, int] = {
    VideoAspect.PORTRAIT: 1,
    VideoAspect.LANDSCAPE: 2,
}
_VIDEO_RESOLUTION_ENUMS: dict[str, int] = {"720p": 1, "360p": 4}


IMAGE_WIRE_MODELS: dict[ImageModel, str] = {
    ImageModel.NARWHAL: "BELUGA",
    ImageModel.HARBOR_SEAL: "HARBOR_SEAL",
    ImageModel.GEM_PIX_2: "GEM_PIX_2",
    ImageModel.BELUGA_THINKING_MED: "BELUGA_THINKING_MED",
}

VALID_VIDEO_SCALES: tuple[str, ...] = ("4k", "1080p", "720p", "270p")
_VIDEO_UPSCALE_ENUMS: dict[str, int] = {"720p": 1, "1080p": 2, "4k": 3}


@dataclass(frozen=True)
class ImageUpscaleTarget:
    wire_key: str
    resolution_enum: int
    unit_credits: int | None = None


@dataclass(frozen=True)
class VideoUpscaleTarget:
    scale: str
    wire_key: str | None
    resolution_enum: int | None
    aspect_slot: int
    unit_credits: int | None
    action: Literal["download_original", "upsample", "gif"]


def resolve_image_upscale_target(
    target_resolution: TargetResolution,
    catalog: ModelCatalog,
    *,
    tier: int | None = None,
) -> ImageUpscaleTarget:
    """从 HTrJv 动态目录解析图片超分变体并校验账号档位权限。"""
    if target_resolution is TargetResolution.RES_4K:
        family, label, res_enum = "upsample_4k", "4k", 2
    else:
        family, label, res_enum = "upsample_2k", "2k", 1

    spec = next(
        (
            m
            for m in catalog.image_upsamplers
            if m.family_id == family or m.matches(label)
        ),
        None,
    )
    if spec is None or not spec.enabled:
        raise FlowApiError(
            detail=f"{label.upper()} image upscale is not enabled in this account's catalog.",
            status=403,
            route="batchexecute:SPrCad",
            charged="no",
            remediation_hint=(
                "Use scale='2k' or check available upsamplers with list_models."
            ),
        )
    if tier is not None and spec.tier_credits.get(tier) is None:
        hint = (
            "4K upscale requires Flow Ultra; use scale='2k'."
            if target_resolution is TargetResolution.RES_4K
            else "Check your Flow subscription plan."
        )
        raise FlowApiError(
            detail=f"{label.upper()} image upscale is not available on this account tier.",
            status=403,
            route="batchexecute:SPrCad",
            charged="no",
            remediation_hint=hint,
        )
    unit_credits = spec.tier_credits.get(tier if tier is not None else 3)
    return ImageUpscaleTarget(
        wire_key=spec.wire_key,
        resolution_enum=res_enum,
        unit_credits=unit_credits,
    )


def resolve_video_upscale_target(
    scale: str,
    *,
    info: MediaRecordInfo,
    catalog: ModelCatalog,
    tier: int | None = None,
) -> VideoUpscaleTarget:
    """从 HTrJv 动态目录与源视频分辨率解析视频超分/导出动作与报价。"""
    scale_norm = scale.strip().lower()
    if scale_norm not in VALID_VIDEO_SCALES:
        msg = f"Unsupported video upscale scale {scale!r}. Choose from {VALID_VIDEO_SCALES}"
        raise ValueError(msg)

    if scale_norm == "270p":
        return VideoUpscaleTarget(
            scale=scale_norm,
            wire_key=None,
            resolution_enum=None,
            aspect_slot=info.aspect_slot,
            unit_credits=0,
            action="gif",
        )

    if info.resolution == scale_norm or (
        scale_norm == "720p" and info.resolution in ("720p", "1080p", "4k")
    ):
        return VideoUpscaleTarget(
            scale=scale_norm,
            wire_key=None,
            resolution_enum=None,
            aspect_slot=info.aspect_slot,
            unit_credits=0,
            action="download_original",
        )

    if info.resolution == "360p" and scale_norm in ("1080p", "4k"):
        raise FlowApiError(
            detail=f"Source clip is 360p; Flow only upscales 360p clips to 720p, not {scale_norm}.",
            status=400,
            route="batchexecute:p0UkFb",
            charged="no",
            remediation_hint="Upscale to 720p first or generate the source clip at 720p.",
        )

    matching = [
        v
        for spec in catalog.video_upsamplers
        if spec.enabled
        for v in spec.variants
        if v.resolution == scale_norm
        and (not v.aspects or info.aspect_slot in v.aspects)
    ]
    if not matching:
        raise FlowApiError(
            detail=f"No enabled video upsampler for {scale_norm}.",
            status=403,
            route="batchexecute:p0UkFb",
            charged="no",
            remediation_hint="Check available upsamplers with list_models.",
        )

    variant = (
        next(
            (v for v in matching if v.tier_credits.get(tier) is not None),
            None,
        )
        if tier is not None
        else matching[0]
    )
    if variant is None:
        hint = (
            "4k requires Flow Ultra; use 1080p or 720p."
            if scale_norm == "4k"
            else "Check your Flow subscription plan."
        )
        raise FlowApiError(
            detail=f"{scale_norm} video upscale is not available on this account tier.",
            status=403,
            route="batchexecute:p0UkFb",
            charged="no",
            remediation_hint=hint,
        )

    unit_credits = variant.credit_cost(
        tier=tier if tier is not None else 3,
        duration=info.duration_s,
        resolution=scale_norm,
    )
    return VideoUpscaleTarget(
        scale=scale_norm,
        wire_key=variant.wire_key,
        resolution_enum=_VIDEO_UPSCALE_ENUMS[scale_norm],
        aspect_slot=info.aspect_slot,
        unit_credits=unit_credits,
        action="upsample",
    )


def resolve_image_wire_model(model: ImageModel | str | None) -> str:
    """将生图模型枚举或动态目录 wire key 转为线上传输 key。"""
    if model is None:
        return IMAGE_WIRE_MODELS[ImageModel.BELUGA_THINKING_MED]
    if isinstance(model, ImageModel):
        return IMAGE_WIRE_MODELS.get(model, model.value)
    return str(model).strip()


def _has_video_references(request: GenerateVideoRequest) -> bool:
    return bool(
        request.reference_images
        or request.ref_names
        or request.reference_entities
        or request.reference_entity_names
        or request.reference_audio is not None
    )


def _has_end_frame(request: GenerateVideoRequest) -> bool:
    return bool(
        request.end_image
        or request.end_image_ref_id
        or request.end_image_ref_display_name
    )


def _video_mode_and_rpc(request: GenerateVideoRequest) -> tuple[str, str]:
    if request.mode is VideoMode.I2V:
        return ("i2v_fl", "nprQif") if _has_end_frame(request) else ("i2v", "eb1hJf")
    if request.mode is VideoMode.R2V or _has_video_references(request):
        return ("r2v", "MZZa6b")
    return ("t2v", "YhhmEf")


def _select_video_variant(
    candidates: list[VideoVariantSpec],
    *,
    request: GenerateVideoRequest,
    catalog: ModelCatalog,
    tier: int | None,
) -> VideoVariantSpec | None:
    if request.resolution is not None:
        candidates = [v for v in candidates if v.resolution == request.resolution]
    elif (default_res := catalog.default_video_resolution(tier)) is not None:
        res_matches = [v for v in candidates if v.resolution == default_res]
        if res_matches:
            candidates = res_matches

    if request.duration is not None:
        candidates = [v for v in candidates if v.duration == request.duration]
    elif candidates:
        dur_8 = [v for v in candidates if v.duration == 8]
        if dur_8:
            candidates = dur_8
        else:
            dated = [v for v in candidates if v.duration is not None]
            if dated:
                min_dur = min(v.duration for v in dated if v.duration is not None)
                candidates = [v for v in dated if v.duration == min_dur]

    return candidates[0] if candidates else None


def resolve_video_target(
    request: GenerateVideoRequest,
    catalog: ModelCatalog,
    *,
    tier: int | None = None,
) -> VideoWireTarget:
    """从 HTrJv 动态目录解析目标 wire_key、RPC 与积分单价。"""
    aspect_slot = _VIDEO_ASPECT_SLOTS.get(request.aspect)
    if aspect_slot is None:
        raise ConfigurationError(
            detail=f"Direct video generation does not support aspect {request.aspect.value!r}.",
            remediation_hint="Use 9:16 (portrait) or 16:9 (landscape).",
        )

    mode, rpcid = _video_mode_and_rpc(request)
    if request.model is not None:
        model_key = (
            request.model.value
            if isinstance(request.model, VideoModel)
            else str(request.model)
        )
    else:
        model_key = catalog.default_video_family or "macaron_cookie"

    spec = catalog.find_video_model(model_key)
    if spec is None or not spec.enabled:
        avail = sorted(m.family_id for m in catalog.video_models if m.enabled)
        raise ConfigurationError(
            detail=f"Video model {model_key!r} is not available in this account's Flow catalog.",
            remediation_hint=f"Choose an enabled model: {', '.join(avail)}.",
        )

    exact = catalog.find_video_variant(
        model_key,
        mode=mode,
        duration=request.duration,
        resolution=request.resolution,
        aspect_slot=aspect_slot,
        tier=tier,
    )
    if exact is not None and exact.wire_key.casefold() == model_key.strip().casefold():
        variant: VideoVariantSpec | None = exact
    else:
        candidates = [
            v
            for v in spec.variants
            if v.mode == mode and (not v.aspects or aspect_slot in v.aspects)
        ]
        if tier is not None:
            candidates = [
                v
                for v in candidates
                if tier in v.tier_credits and v.tier_credits[tier] is not None
            ]
        variant = _select_video_variant(
            candidates, request=request, catalog=catalog, tier=tier
        )

    if variant is None:
        raise ConfigurationError(
            detail=(
                f"No video variant matches model={spec.family_id!r}, mode={mode!r}, "
                f"duration={request.duration}, resolution={request.resolution}, "
                f"aspect={request.aspect.value!r}, tier={tier}."
            ),
            remediation_hint="Adjust model, duration, or resolution (see list_models).",
        )

    res_enum = (
        _VIDEO_RESOLUTION_ENUMS.get(variant.resolution) if variant.resolution else None
    )
    unit_credits = variant.credit_cost(tier=tier if tier is not None else 3)
    return VideoWireTarget(
        wire_key=variant.wire_key,
        aspect_slot=aspect_slot,
        rpcid=rpcid,
        resolution=variant.resolution,
        resolution_enum=res_enum,
        duration=variant.duration,
        unit_credits=unit_credits,
    )


_EXTEND_ASPECT_SLOTS: dict[str, int] = {
    "9:16": 1,
    "portrait": 1,
    "16:9": 2,
    "landscape": 2,
}


def resolve_video_extend_target(
    *,
    info: MediaRecordInfo,
    catalog: ModelCatalog,
    duration: int | None = None,
    aspect: str | None = None,
    resolution: str | None = None,
    tier: int | None = None,
) -> VideoExtendTarget:
    """从 HTrJv 动态目录解析视频续写目标变体与积分报价。"""
    if aspect is not None:
        wanted_slot = _EXTEND_ASPECT_SLOTS.get(aspect.strip().lower())
        if wanted_slot is None:
            raise ConfigurationError(
                detail=f"Unsupported extend aspect {aspect!r}.",
                remediation_hint="Use 9:16 or 16:9, or omit --aspect.",
            )
        if wanted_slot != info.aspect_slot:
            src_label = "9:16" if info.aspect_slot == 1 else "16:9"
            raise ConfigurationError(
                detail=(
                    f"Source clip is {src_label}; Flow extends in the source clip's aspect, "
                    f"not {aspect!r}."
                ),
                remediation_hint="Drop --aspect so extend matches the source clip.",
            )

    aspect_slot = info.aspect_slot
    preferred = catalog.default_video_family or "macaron_cookie"
    ordered_specs = sorted(
        (m for m in catalog.video_models if m.enabled),
        key=lambda m: 0 if m.family_id == preferred else 1,
    )
    variants: list[VideoVariantSpec] = []
    for spec in ordered_specs:
        found = [
            v
            for v in spec.variants
            if v.mode == "extend" and (not v.aspects or aspect_slot in v.aspects)
        ]
        if found:
            variants = found
            break

    if not variants:
        raise FlowApiError(
            detail="No enabled video extend model in this account's Flow catalog.",
            status=403,
            route="batchexecute:fZytfe",
            charged="no",
            remediation_hint="Check available models with list_models.",
        )

    if tier is not None:
        variants = [
            v
            for v in variants
            if tier in v.tier_credits and v.tier_credits[tier] is not None
        ]
        if not variants:
            raise FlowApiError(
                detail="Video extend is not available on this account tier.",
                status=403,
                route="batchexecute:fZytfe",
                charged="no",
                remediation_hint="Video extend requires a paid Flow plan.",
            )

    target_res = resolution or catalog.default_video_resolution(tier) or "720p"
    res_matches = [v for v in variants if v.resolution == target_res]
    if res_matches:
        variants = res_matches
    elif resolution is not None:
        raise ConfigurationError(
            detail=f"Video extend does not support resolution {resolution!r} on this account.",
            remediation_hint="Use 720p or 360p, or omit resolution.",
        )

    if duration is not None:
        variants = [v for v in variants if v.duration == duration]
    else:
        dur_8 = [v for v in variants if v.duration == 8]
        if dur_8:
            variants = dur_8
        else:
            dated = [v for v in variants if v.duration is not None]
            if dated:
                min_dur = min(v.duration for v in dated if v.duration is not None)
                variants = [v for v in dated if v.duration == min_dur]

    if not variants:
        raise ConfigurationError(
            detail=(
                f"No extend variant matches duration={duration}, "
                f"resolution={target_res}, tier={tier}."
            ),
            remediation_hint="Pass duration between 3 and 10 seconds.",
        )

    variant = variants[0]
    eff_tier = tier if tier is not None else 3
    res_enum = (
        _VIDEO_RESOLUTION_ENUMS.get(variant.resolution) if variant.resolution else None
    )
    return VideoExtendTarget(
        wire_key=variant.wire_key,
        aspect_slot=aspect_slot,
        duration=variant.duration or duration or 8,
        resolution=variant.resolution,
        resolution_enum=res_enum,
        unit_credits=variant.credit_cost(tier=eff_tier),
    )


def resolve_video_edit_target(
    request: EditVideoRequest,
    *,
    info: MediaRecordInfo,
    catalog: ModelCatalog,
    tier: int | None = None,
) -> VideoEditTarget:
    """从 HTrJv 动态目录解析 V2V 编辑变体、时长上限与积分报价。"""
    if request.aspect is not None:
        aspect_slot = _VIDEO_ASPECT_SLOTS.get(request.aspect)
        if aspect_slot is None:
            raise ConfigurationError(
                detail=f"Video edit does not support aspect {request.aspect.value!r}.",
                remediation_hint="Use 9:16 or 16:9.",
            )
    else:
        aspect_slot = info.aspect_slot

    if request.model is not None:
        model_key = request.model.value
    else:
        default_spec = (
            catalog.find_video_model(catalog.default_video_family)
            if catalog.default_video_family
            else None
        )
        if (
            default_spec is not None
            and default_spec.enabled
            and "edit" in default_spec.modes
        ):
            model_key = default_spec.family_id
        else:
            edit_spec = next(
                (m for m in catalog.video_models if m.enabled and "edit" in m.modes),
                None,
            )
            model_key = (
                edit_spec.family_id
                if edit_spec is not None
                else EDIT_DEFAULT_MODEL.value
            )

    spec = catalog.find_video_model(model_key)
    if spec is None or not spec.enabled:
        avail = sorted(m.family_id for m in catalog.video_models if m.enabled)
        raise ConfigurationError(
            detail=(
                f"Video edit model {model_key!r} is not available in this "
                "account's Flow catalog."
            ),
            remediation_hint=f"Choose an enabled model: {', '.join(avail)}.",
        )

    candidates = [
        v
        for v in spec.variants
        if v.mode == "edit" and (not v.aspects or aspect_slot in v.aspects)
    ]
    if tier is not None:
        candidates = [
            v
            for v in candidates
            if tier in v.tier_credits and v.tier_credits[tier] is not None
        ]
    if not candidates:
        raise FlowApiError(
            detail=f"Video edit is not available for {model_key!r} on tier={tier}.",
            status=403,
            route="batchexecute:jIps6",
            charged="no",
            remediation_hint="Check available models with list_models.",
        )

    target_res = request.resolution or catalog.default_video_resolution(tier) or "720p"
    res_matches = [v for v in candidates if v.resolution == target_res]
    if res_matches:
        candidates = res_matches
    elif request.resolution is not None:
        raise ConfigurationError(
            detail=f"Video edit does not support resolution {request.resolution!r}.",
            remediation_hint="Use 720p or 360p.",
        )

    variant = candidates[0]
    if variant.ref_cap and len(request.reference_images) > variant.ref_cap:
        raise ConfigurationError(
            detail=(
                f"Video edit allows at most {variant.ref_cap} reference images, "
                f"got {len(request.reference_images)}."
            ),
            remediation_hint="Reduce the number of reference_images.",
        )

    eff_tier = tier if tier is not None else 3
    bounds = variant.variable_duration_bounds(
        tier=eff_tier, resolution=variant.resolution
    )
    max_duration_s = bounds[1] if bounds else 10
    unit_credits = variant.credit_cost(
        tier=eff_tier,
        duration=info.duration_sec or info.duration_s,
        resolution=variant.resolution,
    )
    res_enum = (
        _VIDEO_RESOLUTION_ENUMS.get(variant.resolution) if variant.resolution else None
    )
    return VideoEditTarget(
        wire_key=variant.wire_key,
        aspect_slot=aspect_slot,
        resolution=variant.resolution,
        resolution_enum=res_enum,
        max_duration_s=max_duration_s,
        unit_credits=unit_credits,
    )


def plan_visibility(setting: VisibilitySetting | str) -> BrowserVisibility:
    try:
        resolved_setting = VisibilitySetting(setting)
    except ValueError:
        resolved_setting = VisibilitySetting.AUTO

    if resolved_setting == VisibilitySetting.HEADED:
        return BrowserVisibility.HEADED
    return BrowserVisibility.HEADLESS
