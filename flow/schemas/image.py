"""图片生成请求值对象与请求体构造器（纯数据模块，无 I/O）。"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .model_catalog import ModelCatalog

from .model_catalog import normalize_model_key

__all__ = [
    "Aspect",
    "GenerateImageRequest",
    "ImageRef",
    "Model",
    "ImageResolution",
    "ThinkingLevel",
    "IMAGES_MISSING_HINT",
    "images_missing_warning",
    "resolution_downgraded_warning",
    "resolve_image_model",
]


IMAGES_MISSING_HINT = (
    "Flow returned fewer images than requested. The returned images are kept; "
    "check the project in Flow before requesting the rest."
)


def images_missing_warning(requested: int, returned: int) -> list[dict[str, Any]]:
    """返回图片数量不足时的 warnings 条目，数量足够时返回空列表。"""
    if returned >= requested:
        return []
    return [{"type": "images_missing", "requested": requested, "returned": returned}]


_MIN_2K_LONG_EDGE = 1800  # 2K 各比例长边均 >= 1800，1K 均 <= 1408


def resolution_downgraded_warning(
    requested: ImageResolution | None, dimensions: Sequence[tuple[int, int]]
) -> list[dict[str, Any]]:
    """返回请求 2K 但实际落到 1K 档时的降级警告。"""
    if requested is not ImageResolution.RES_2K:
        return []
    for w, h in dimensions:
        if max(w, h) < _MIN_2K_LONG_EDGE:
            return [
                {
                    "type": "resolution_downgraded",
                    "requested": requested.value,
                    "actual": [w, h],
                    "detail": (
                        f"Requested {requested.value} but Flow returned {w}x{h}; "
                        f"model may not support {requested.value}."
                    ),
                }
            ]
    return []


class Aspect(StrEnum):
    """图片画幅枚举（对应线上传输的 ``IMAGE_ASPECT_RATIO_*``）。"""

    PORTRAIT = "IMAGE_ASPECT_RATIO_PORTRAIT"
    LANDSCAPE = "IMAGE_ASPECT_RATIO_LANDSCAPE"
    SQUARE = "IMAGE_ASPECT_RATIO_SQUARE"
    LANDSCAPE_FOUR_THREE = "IMAGE_ASPECT_RATIO_LANDSCAPE_FOUR_THREE"
    PORTRAIT_THREE_FOUR = "IMAGE_ASPECT_RATIO_PORTRAIT_THREE_FOUR"

    @classmethod
    def from_cli(cls, cli: str | None) -> Aspect:
        """将 CLI 比例字符串映射为枚举，``None`` 默认返回 PORTRAIT。"""
        if cli is None:
            return cls.PORTRAIT
        if cli not in _ASPECT_FROM_CLI:
            msg = f"Unsupported image aspect ratio {cli!r}; choose from {sorted(_ASPECT_FROM_CLI)}"
            raise ValueError(
                msg,
            )
        return _ASPECT_FROM_CLI[cli]


class Model(StrEnum):
    """图片生成模型枚举。"""

    NARWHAL = "NARWHAL"
    GEM_PIX_2 = "GEM_PIX_2"
    HARBOR_SEAL = "HARBOR_SEAL"
    BELUGA_THINKING_MED = "BELUGA_THINKING_MED"

    @classmethod
    def from_cli(cls, cli: str | None) -> Model:
        """将 CLI 别名映射为模型枚举，``None`` 默认返回 BELUGA_THINKING_MED。"""
        if cli is None:
            return cls.BELUGA_THINKING_MED
        key = normalize_model_key(cli)
        if key not in _MODEL_FROM_CLI:
            msg = (
                f"Unknown image model {cli!r}; choose from "
                f"{sorted(MODEL_LABELS.values())}"
            )
            raise ValueError(
                msg,
            )
        return _MODEL_FROM_CLI[key]


class ImageResolution(StrEnum):
    """图片分辨率档位（1K / 2K）。"""

    RES_1K = "1k"
    RES_2K = "2k"

    @classmethod
    def from_cli(cls, cli: str | None) -> ImageResolution | None:
        if cli is None:
            return None
        key = cli.strip().lower()
        if key not in _IMAGE_RESOLUTION_FROM_CLI:
            msg = f"Unknown image resolution {cli!r}; choose from {sorted({r.value for r in cls})}"
            raise ValueError(msg)
        return _IMAGE_RESOLUTION_FROM_CLI[key]


_IMAGE_RESOLUTION_FROM_CLI: Mapping[str, ImageResolution] = MappingProxyType(
    {
        "1k": ImageResolution.RES_1K,
        "2k": ImageResolution.RES_2K,
    },
)


class ThinkingLevel(StrEnum):
    """图片推理深度档位（Low / Medium / High）。"""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"

    @classmethod
    def from_cli(cls, cli: str | None) -> ThinkingLevel | None:
        if cli is None:
            return None
        key = cli.strip().lower()
        if key not in _THINKING_LEVEL_FROM_CLI:
            msg = f"Unknown thinking level {cli!r}; choose from {sorted({t.value for t in cls})}"
            raise ValueError(msg)
        return _THINKING_LEVEL_FROM_CLI[key]


_THINKING_LEVEL_FROM_CLI: Mapping[str, ThinkingLevel] = MappingProxyType(
    {
        "low": ThinkingLevel.LOW,
        "minimal": ThinkingLevel.LOW,
        "medium": ThinkingLevel.MEDIUM,
        "high": ThinkingLevel.HIGH,
    },
)


_ASPECT_FROM_CLI: Mapping[str, Aspect] = MappingProxyType(
    {
        "9:16": Aspect.PORTRAIT,
        "16:9": Aspect.LANDSCAPE,
        "1:1": Aspect.SQUARE,
        "4:3": Aspect.LANDSCAPE_FOUR_THREE,
        "3:4": Aspect.PORTRAIT_THREE_FOUR,
    },
)

_MODEL_FROM_CLI: Mapping[str, Model] = MappingProxyType(
    {
        "nano_banana_2_1": Model.NARWHAL,
        "nano_banana_2": Model.NARWHAL,
        "nano_2_1": Model.NARWHAL,
        "nano2": Model.NARWHAL,
        "beluga": Model.NARWHAL,
        "beluga_display": Model.NARWHAL,
        "narwhal": Model.NARWHAL,
        "nano_banana_pro": Model.GEM_PIX_2,
        "nano_pro": Model.GEM_PIX_2,
        "gem_pix_2": Model.GEM_PIX_2,
        "nano_banana_2_lite": Model.HARBOR_SEAL,
        "nano2_lite": Model.HARBOR_SEAL,
        "nano_lite": Model.HARBOR_SEAL,
        "harbor_seal": Model.HARBOR_SEAL,
        "nano_banana_3": Model.BELUGA_THINKING_MED,
        "nano_3": Model.BELUGA_THINKING_MED,
        "nano3": Model.BELUGA_THINKING_MED,
        "beluga_thinking_med": Model.BELUGA_THINKING_MED,
        "paper_volcano": Model.BELUGA_THINKING_MED,
    },
)

# 仅用于展示，勿用于 UI 菜单文本匹配（多语言约束）
MODEL_LABELS: Mapping[Model, str] = MappingProxyType(
    {
        Model.NARWHAL: "Nano Banana 2.1",
        Model.GEM_PIX_2: "Nano Banana Pro",
        Model.HARBOR_SEAL: "Nano Banana 2 Lite",
        Model.BELUGA_THINKING_MED: "Nano Banana 3",
    },
)

# 各模型 I2I 参考图数量上限（超出时服务端会静默截断）
MAX_IMAGE_REFERENCES = 14
_IMAGE_REFERENCE_CAP: Mapping[Model, int] = MappingProxyType(
    {
        Model.NARWHAL: 10,
        Model.GEM_PIX_2: 10,
        Model.HARBOR_SEAL: 10,
        Model.BELUGA_THINKING_MED: 14,
    },
)


_IMAGE_WIRE_KEY_RE = re.compile(r"^[A-Z0-9][A-Z0-9_]{2,63}$")


def resolve_image_model(
    cli: str | None, *, catalog: ModelCatalog | None = None
) -> Model | str:
    """解析 CLI 别名或实时目录模型名；离线时透传合法 wire key。"""
    if cli is None:
        if catalog is not None and catalog.default_image_family:
            spec = catalog.find_image_model(catalog.default_image_family)
            if spec is not None and spec.enabled:
                try:
                    return Model(spec.wire_key)
                except ValueError:
                    return spec.wire_key
        return Model.BELUGA_THINKING_MED

    key = normalize_model_key(cli)
    if key in _MODEL_FROM_CLI:
        return _MODEL_FROM_CLI[key]

    if catalog is not None:
        spec = catalog.find_image_model(cli)
        if spec is not None:
            try:
                return Model(spec.wire_key)
            except ValueError:
                return spec.wire_key
        if _IMAGE_WIRE_KEY_RE.fullmatch(cli.strip()):
            return cli.strip()
        avail = sorted({m.label for m in catalog.image_models if m.enabled})
        raise ValueError(f"Unknown image model {cli!r}; choose from {avail}")

    if _IMAGE_WIRE_KEY_RE.fullmatch(cli.strip()):
        return cli.strip()
    msg = (
        f"Unknown image model {cli!r}; choose from "
        f"{sorted(MODEL_LABELS.values())}"
    )
    raise ValueError(msg)


def reference_cap_for(
    model: Model | str | None, *, catalog: ModelCatalog | None = None
) -> int:
    """返回模型允许的最大参考图数量，未知或未指定模型回退到 MAX_IMAGE_REFERENCES。"""
    if model is None:
        return MAX_IMAGE_REFERENCES
    if catalog is not None:
        key = model.value if isinstance(model, Model) else model
        spec = catalog.find_image_model(key)
        if spec is not None and spec.ref_cap > 0:
            return spec.ref_cap
    if isinstance(model, Model):
        return _IMAGE_REFERENCE_CAP.get(model, MAX_IMAGE_REFERENCES)
    try:
        return _IMAGE_REFERENCE_CAP.get(Model(model), MAX_IMAGE_REFERENCES)
    except ValueError:
        return MAX_IMAGE_REFERENCES


def aspect_choices() -> dict[str, str]:
    return {ratio: aspect.value for ratio, aspect in _ASPECT_FROM_CLI.items()}


@dataclass(frozen=True)
class ImageRef:
    """I2I 参考图，通过媒体 UUID 标识（``display_name`` / ``local_path`` 仅用于 UI 选取与兜底）。"""

    name: str
    display_name: str = ""
    local_path: str = ""
    local_sha256: str = ""
    #: 仅当图片属于当前目标项目时为 True
    in_project: bool = False

    def __post_init__(self) -> None:
        if not self.name or self.name != self.name.strip():
            msg = (
                "ImageRef.name must be a non-empty UUID string with no "
                "leading or trailing whitespace"
            )
            raise ValueError(
                msg,
            )
        if bool(self.local_path) != bool(self.local_sha256):
            raise ValueError(
                "ImageRef local_path and local_sha256 must be supplied together"
            )


@dataclass(frozen=True)
class GenerateImageRequest:
    """单次图片生成请求。"""

    prompt: str
    aspect: Aspect = Aspect.PORTRAIT
    model: Model | str | None = None
    refs: tuple[ImageRef, ...] = ()
    ref_paths: tuple[Path, ...] = ()
    reference_entities: tuple[str, ...] = ()
    reference_entity_names: tuple[str, ...] = ()
    count: int = 1
    thinking_level: ThinkingLevel | None = None
    resolution: ImageResolution | None = None

    def __post_init__(self) -> None:
        if not self.prompt or not self.prompt.strip():
            msg = "GenerateImageRequest.prompt must be non-empty"
            raise ValueError(msg)
        if not 1 <= self.count <= 4:
            msg = f"GenerateImageRequest.count must be 1–4, got {self.count}"
            raise ValueError(msg)
        n_refs = len(self.refs) + len(self.ref_paths) + len(self.reference_entities)
        cap = reference_cap_for(self.model)
        if n_refs > cap:
            msg = f"{self.model} allows at most {cap} reference(s); got {n_refs}"
            raise ValueError(
                msg,
            )
