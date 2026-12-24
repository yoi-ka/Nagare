"""Parse and cache Flow's ``HTrJv`` dynamic model catalog."""

import time
from types import MappingProxyType

from core import WireFormatError

from ..schemas import (
    ImageModelSpec,
    ModelCatalog,
    VideoModelSpec,
    VideoVariantSpec,
    clean_model_label,
)
from ._json import as_list

_IMAGE_RES_MAP: dict[int, str] = {1: "1k", 2: "2k"}
_VIDEO_RES_MAP: dict[int, str] = {1: "720p", 2: "1080p", 3: "4k", 4: "360p"}
_THINKING_MAP: dict[int, str] = {2: "low", 3: "medium", 4: "high"}
_IMAGE_UPSAMPLE_CAPS = frozenset({5, 6, 8})
_VIDEO_UPSAMPLE_CAPS = frozenset({15, 16, 21})

CATALOG_TTL_S = 600.0
_cache: dict[str, tuple[float, ModelCatalog]] = {}


def get_cached_catalog(profile: str) -> ModelCatalog | None:
    entry = _cache.get(profile)
    if entry is None:
        return None
    expires_at, catalog = entry
    if time.monotonic() >= expires_at:
        _cache.pop(profile, None)
        return None
    return catalog


def set_cached_catalog(
    profile: str, catalog: ModelCatalog, *, ttl_s: float = CATALOG_TTL_S
) -> None:
    _cache[profile] = (time.monotonic() + ttl_s, catalog)


def clear_cached_catalog(profile: str | None = None) -> None:
    if profile is None:
        _cache.clear()
    else:
        _cache.pop(profile, None)


def _flatten_ints(node: object) -> set[int]:
    out: set[int] = set()
    if isinstance(node, int) and not isinstance(node, bool):
        out.add(node)
    elif isinstance(node, list):
        for item in node:
            out.update(_flatten_ints(item))
    return out


def _parse_tier_credits(raw: object) -> MappingProxyType[int, int | None]:
    result: dict[int, int | None] = {}
    rows = as_list(raw) or []
    for row in rows:
        item = as_list(row)
        if not item or len(item) < 2 or not isinstance(item[0], int):
            continue
        tier = item[0]
        cost: int | None = None
        box = as_list(item[1])
        if box and isinstance(box[0], list):
            cost = box[0][1] if len(box[0]) >= 2 and isinstance(box[0][1], int) else 0
        result[tier] = cost
    return MappingProxyType(result)


def _parse_aliases(raw: object) -> tuple[str, ...]:
    rows = as_list(raw) or []
    out: list[str] = []
    for row in rows:
        if isinstance(row, str) and row.strip():
            out.append(row.strip())
        elif (
            isinstance(row, list) and row and isinstance(row[0], str) and row[0].strip()
        ):
            out.append(row[0].strip())
    return tuple(out)


def _parse_defaults(
    raw: object,
) -> tuple[str | None, str | None, MappingProxyType[int, str]]:
    rows = as_list(raw) or []
    default_img: str | None = None
    default_vid: str | None = None
    tier_vid_res: dict[int, str] = {}
    for row in rows:
        item = as_list(row)
        if not item or len(item) < 2:
            continue
        tier = (
            item[0]
            if isinstance(item[0], int) and not isinstance(item[0], bool)
            else None
        )
        cfg = as_list(item[1])
        if not cfg:
            continue
        if len(cfg) >= 4 and not (default_img or default_vid):
            img = cfg[2] if isinstance(cfg[2], str) else None
            vid = cfg[3] if isinstance(cfg[3], str) else None
            if img or vid:
                default_img, default_vid = img, vid
        if (
            tier is not None
            and len(cfg) > 6
            and isinstance(cfg[6], int)
            and cfg[6] in _VIDEO_RES_MAP
        ):
            tier_vid_res[tier] = _VIDEO_RES_MAP[cfg[6]]
    return default_img, default_vid, MappingProxyType(tier_vid_res)


def _parse_legacy_labels(raw: object) -> MappingProxyType[str, str]:
    labels: dict[str, str] = {}
    for row in as_list(raw) or []:
        item = as_list(row)
        if not item or len(item) < 2 or not isinstance(item[0], str):
            continue
        names = as_list(item[1])
        if names and isinstance(names[0], str):
            labels[item[0]] = names[0]
    return MappingProxyType(labels)


def _classify_video_mode(caps: set[int]) -> str:
    if caps & _VIDEO_UPSAMPLE_CAPS:
        return "upsample"
    if 20 in caps:
        return "edit"
    if 14 in caps:
        return "extend"
    if 6 in caps:
        return "r2v"
    if 5 in caps and 7 in caps:
        return "i2v_fl"
    if 5 in caps:
        return "i2v"
    if 1 in caps:
        return "t2v"
    return "unknown"


def _parse_variable_credits(raw: object) -> MappingProxyType[tuple[int, int, str], int]:
    table: dict[tuple[int, int, str], int] = {}
    outer = as_list(raw)
    if not outer or not isinstance(outer[0], list):
        return MappingProxyType(table)
    for row in outer[0]:
        pair = as_list(row)
        if not pair or len(pair) < 2:
            continue
        key = as_list(pair[0])
        val = as_list(pair[1])
        if (
            key
            and len(key) >= 3
            and isinstance(key[0], int)
            and isinstance(key[1], int)
            and isinstance(key[2], int)
            and val
            and len(val) >= 2
            and isinstance(val[1], int)
        ):
            res_str = _VIDEO_RES_MAP.get(key[2], str(key[2]))
            table[(key[0], key[1], res_str)] = val[1]
    return MappingProxyType(table)


def _parse_video_variant(raw: object) -> VideoVariantSpec | None:
    v = as_list(raw)
    if not v or not isinstance(v[0], str):
        return None
    wire_key = v[0]
    tier_credits = _parse_tier_credits(v[4] if len(v) > 4 else None)
    caps = _flatten_ints(v[7] if len(v) > 7 else None)
    mode = _classify_video_mode(caps)
    ref_cap = v[9] if len(v) > 9 and isinstance(v[9], int) else 0
    aspects: tuple[int, ...] = ()
    if len(v) > 12 and isinstance(v[12], list) and v[12] and isinstance(v[12][0], list):
        aspects = tuple(x for x in v[12][0] if isinstance(x, int))
    duration = v[16] if len(v) > 16 and isinstance(v[16], int) else None
    resolution: str | None = None
    if len(v) > 23 and isinstance(v[23], list) and v[23] and isinstance(v[23][0], list):
        for code in v[23][0]:
            if isinstance(code, int) and code in _VIDEO_RES_MAP:
                resolution = _VIDEO_RES_MAP[code]
                break
    variable_credits = _parse_variable_credits(v[25] if len(v) > 25 else None)
    return VideoVariantSpec(
        wire_key=wire_key,
        mode=mode,
        duration=duration,
        resolution=resolution,
        aspects=aspects,
        ref_cap=ref_cap,
        tier_credits=tier_credits,
        variable_credits=variable_credits,
    )


def _parse_video_families(
    raw: object, *, default_family: str | None
) -> tuple[tuple[VideoModelSpec, ...], tuple[VideoModelSpec, ...]]:
    models: list[VideoModelSpec] = []
    upsamplers: list[VideoModelSpec] = []
    for entry in as_list(raw) or []:
        item = as_list(entry)
        if (
            not item
            or len(item) < 4
            or not isinstance(item[0], str)
            or not isinstance(item[3], str)
        ):
            continue
        label, raw_variants = item[0], as_list(item[1]) or []
        enabled, family_id = bool(item[2]), item[3]
        aliases = _parse_aliases(item[4] if len(item) > 4 else None)
        variants = tuple(
            parsed
            for rv in raw_variants
            if (parsed := _parse_video_variant(rv)) is not None
        )
        is_upsampler = "upsampler" in family_id or (
            bool(variants) and all(v.mode == "upsample" for v in variants)
        )
        spec = VideoModelSpec(
            family_id=family_id,
            label=clean_model_label(label),
            enabled=enabled,
            is_upsampler=is_upsampler,
            is_default=(family_id == default_family),
            variants=variants,
            aliases=aliases,
        )
        (upsamplers if is_upsampler else models).append(spec)
    return tuple(models), tuple(upsamplers)


def _parse_image_families(
    raw: object, *, default_family: str | None
) -> tuple[tuple[ImageModelSpec, ...], tuple[ImageModelSpec, ...]]:
    models: list[ImageModelSpec] = []
    upsamplers: list[ImageModelSpec] = []
    for entry in as_list(raw) or []:
        item = as_list(entry)
        if (
            not item
            or len(item) < 4
            or not isinstance(item[0], str)
            or not isinstance(item[3], str)
        ):
            continue
        label, raw_variants = item[0], as_list(item[1]) or []
        enabled, family_id = bool(item[2]), item[3]
        aliases = _parse_aliases(item[4] if len(item) > 4 else None)
        v = as_list(raw_variants[0]) if raw_variants else None
        if not v or not isinstance(v[0], str):
            continue
        wire_key = v[0]
        tier_credits = _parse_tier_credits(v[4] if len(v) > 4 else None)
        caps = _flatten_ints(v[8] if len(v) > 8 else None)
        is_upsampler = bool(caps & _IMAGE_UPSAMPLE_CAPS) or "upsample" in family_id
        ref_cap = v[9] if len(v) > 9 and isinstance(v[9], int) else 0
        resolutions: list[str] = []
        if len(v) > 23 and isinstance(v[23], list):
            res_block = as_list(v[23])
            if res_block and len(res_block) > 2 and isinstance(res_block[2], list):
                for code in res_block[2]:
                    if isinstance(code, int) and code in _IMAGE_RES_MAP:
                        resolutions.append(_IMAGE_RES_MAP[code])
        thinking_levels: list[str] = []
        if len(v) > 26 and isinstance(v[26], list):
            for code in v[26]:
                if isinstance(code, int) and code in _THINKING_MAP:
                    thinking_levels.append(_THINKING_MAP[code])
        default_thinking: str | None = None
        if len(v) > 27 and isinstance(v[27], int):
            default_thinking = _THINKING_MAP.get(v[27])
        spec = ImageModelSpec(
            family_id=family_id,
            wire_key=wire_key,
            label=clean_model_label(label),
            enabled=enabled,
            is_upsampler=is_upsampler,
            is_default=(family_id == default_family),
            ref_cap=ref_cap,
            resolutions=tuple(resolutions),
            thinking_levels=tuple(thinking_levels),
            default_thinking_level=default_thinking,
            tier_credits=tier_credits,
            aliases=aliases,
        )
        (upsamplers if is_upsampler else models).append(spec)
    return tuple(models), tuple(upsamplers)


def parse_model_catalog(payload: object) -> ModelCatalog:
    """Decode ``HTrJv`` response frame into a typed :class:`ModelCatalog`."""
    outer = as_list(payload)
    root = as_list(outer[0]) if outer else None
    if root is None or len(root) < 6:
        raise WireFormatError(
            "Unexpected HTrJv catalog response shape",
            route="batchexecute:HTrJv",
            charged="no",
        )
    default_img, default_vid, tier_vid_res = _parse_defaults(root[2])
    legacy_labels = _parse_legacy_labels(root[3])
    video_models, video_upsamplers = _parse_video_families(
        root[4], default_family=default_vid
    )
    image_models, image_upsamplers = _parse_image_families(
        root[5], default_family=default_img
    )
    return ModelCatalog(
        source="live",
        default_image_family=default_img,
        default_video_family=default_vid,
        image_models=image_models,
        image_upsamplers=image_upsamplers,
        video_models=video_models,
        video_upsamplers=video_upsamplers,
        legacy_labels=legacy_labels,
        tier_default_video_resolution=tier_vid_res,
    )
