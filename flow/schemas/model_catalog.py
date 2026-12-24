"""Model catalog schemas and dynamic HTrJv spec models."""

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

_VIDEO_FAMILY_ALIASES: Mapping[str, str] = MappingProxyType(
    {
        "omni_1_2_flash": "macaron_cookie",
        "veo_3_1_lite_lower_priority": "veo_3_1_lite_low_priority",
    }
)


_EMOJI_RE = re.compile(r"[\U00010000-\U0010ffff\u2600-\u27bf\ufe0f]+")


def normalize_model_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")


def clean_model_label(label: str) -> str:
    cleaned = " ".join(_EMOJI_RE.sub("", label).split())
    return cleaned or label.strip()


@dataclass(frozen=True)
class ImageModelSpec:
    """Single image model or upsampler entry parsed from ``HTrJv``."""

    family_id: str
    wire_key: str
    label: str
    enabled: bool
    is_upsampler: bool
    is_default: bool
    ref_cap: int
    resolutions: tuple[str, ...]
    thinking_levels: tuple[str, ...]
    default_thinking_level: str | None
    tier_credits: Mapping[int, int | None]
    aliases: tuple[str, ...] = ()

    def matches(self, name: str) -> bool:
        norm = normalize_model_key(name)
        if norm in (
            normalize_model_key(self.wire_key),
            normalize_model_key(self.family_id),
            normalize_model_key(self.label),
        ):
            return True
        return any(normalize_model_key(a) == norm for a in self.aliases)


@dataclass(frozen=True)
class VideoVariantSpec:
    """One concrete video variant (mode + duration + resolution) inside a family."""

    wire_key: str
    mode: str
    duration: int | None
    resolution: str | None
    aspects: tuple[int, ...]
    ref_cap: int
    tier_credits: Mapping[int, int | None]
    variable_credits: Mapping[tuple[int, int, str], int]

    def variable_duration_bounds(
        self, *, tier: int, resolution: str | None = None
    ) -> tuple[int, int] | None:
        """Return ``(min_s, max_s)`` supported by ``variable_credits`` for *tier*."""
        if not self.variable_credits:
            return None
        durs = [
            d
            for (t, d, r) in self.variable_credits
            if t == tier and (resolution is None or r == resolution)
        ]
        if not durs and resolution is not None:
            durs = [d for (t, d, _) in self.variable_credits if t == tier]
        return (min(durs), max(durs)) if durs else None

    def credit_cost(
        self,
        *,
        tier: int = 3,
        duration: int | float | None = None,
        resolution: str | None = None,
    ) -> int | None:
        """Return credit cost for given tier/duration/resolution if known."""
        if self.variable_credits:
            dur = duration if duration is not None else self.duration
            if dur is None:
                return None
            res = resolution or self.resolution or "720p"
            sec = max(1, math.floor(round(float(dur) * 1000) / 1000))
            bounds = self.variable_duration_bounds(tier=tier, resolution=res)
            if bounds is not None:
                sec = max(bounds[0], min(bounds[1], sec))
            return self.variable_credits.get((tier, sec, res))
        return self.tier_credits.get(tier)


@dataclass(frozen=True)
class VideoModelSpec:
    """Video model family or upsampler parsed from ``HTrJv``."""

    family_id: str
    label: str
    enabled: bool
    is_upsampler: bool
    is_default: bool
    variants: tuple[VideoVariantSpec, ...]
    aliases: tuple[str, ...] = ()

    @property
    def modes(self) -> tuple[str, ...]:
        seen: list[str] = []
        for v in self.variants:
            if v.mode not in seen:
                seen.append(v.mode)
        return tuple(seen)

    @property
    def durations(self) -> tuple[int, ...]:
        vals = sorted({v.duration for v in self.variants if v.duration is not None})
        return tuple(vals)

    @property
    def resolutions(self) -> tuple[str, ...]:
        seen: list[str] = []
        for v in self.variants:
            if v.resolution and v.resolution not in seen:
                seen.append(v.resolution)
        return tuple(seen)

    @property
    def ref_cap(self) -> int:
        return max((v.ref_cap for v in self.variants), default=0)

    def matches(self, name: str) -> bool:
        norm = normalize_model_key(name)
        if norm in (normalize_model_key(self.family_id), normalize_model_key(self.label)):
            return True
        if any(normalize_model_key(a) == norm for a in self.aliases):
            return True
        return any(normalize_model_key(v.wire_key) == norm for v in self.variants)


@dataclass(frozen=True)
class ModelCatalog:
    """Account-scoped Flow model catalog."""

    source: Literal["live", "static"]
    default_image_family: str | None
    default_video_family: str | None
    image_models: tuple[ImageModelSpec, ...]
    image_upsamplers: tuple[ImageModelSpec, ...]
    video_models: tuple[VideoModelSpec, ...]
    video_upsamplers: tuple[VideoModelSpec, ...]
    legacy_labels: Mapping[str, str]
    tier_default_video_resolution: Mapping[int, str] = MappingProxyType({})

    def default_video_resolution(self, tier: int | None) -> str | None:
        if tier is None:
            return None
        return self.tier_default_video_resolution.get(tier)

    def find_image_model(
        self, name: str, *, include_upsamplers: bool = False
    ) -> ImageModelSpec | None:
        pool = (
            (*self.image_models, *self.image_upsamplers)
            if include_upsamplers
            else self.image_models
        )
        for spec in pool:
            if spec.matches(name):
                return spec
        return None

    def find_video_model(
        self, name: str, *, include_upsamplers: bool = False
    ) -> VideoModelSpec | None:
        pool = (
            (*self.video_models, *self.video_upsamplers)
            if include_upsamplers
            else self.video_models
        )
        for spec in pool:
            if spec.matches(name):
                return spec
        if (alias := _VIDEO_FAMILY_ALIASES.get(normalize_model_key(name))) is not None:
            for spec in pool:
                if spec.matches(alias):
                    return spec
        return None

    def find_video_variant(
        self,
        family_or_key: str,
        *,
        mode: str,
        duration: int | None = None,
        resolution: str | None = None,
        aspect_slot: int | None = None,
        tier: int | None = None,
    ) -> VideoVariantSpec | None:
        spec = self.find_video_model(family_or_key, include_upsamplers=True)
        if spec is None:
            return None
        norm_key = normalize_model_key(family_or_key)
        exact = [v for v in spec.variants if normalize_model_key(v.wire_key) == norm_key]
        candidates = exact if exact else [v for v in spec.variants if v.mode == mode]
        if exact and mode:
            candidates = [v for v in candidates if v.mode == mode]
        if resolution is not None:
            candidates = [v for v in candidates if v.resolution == resolution]
        if duration is not None:
            candidates = [v for v in candidates if v.duration == duration]
        if aspect_slot is not None:
            candidates = [
                v for v in candidates if not v.aspects or aspect_slot in v.aspects
            ]
        if tier is not None:
            candidates = [
                v
                for v in candidates
                if tier in v.tier_credits and v.tier_credits[tier] is not None
            ]
        return candidates[0] if candidates else None
