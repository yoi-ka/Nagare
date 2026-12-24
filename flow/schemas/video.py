"""视频生成值对象与请求校验（纯数据模块，无 I/O）。"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .model_catalog import ModelCatalog

from .model_catalog import normalize_model_key


class Mode(StrEnum):
    T2V = "t2v"
    I2V = "i2v"
    R2V = "r2v"


class Tier(StrEnum):
    FAST = "fast"
    QUALITY = "quality"


class VideoModel(StrEnum):
    """Flow 编辑器模型选择器提供的视频模型枚举（纯数据，不含 DOM 选择器）。"""

    OMNI_1_2_FLASH = "omni_1_2_flash"
    VEO_3_1_LITE = "veo_3_1_lite"
    VEO_3_1_LITE_LOWER_PRIORITY = "veo_3_1_lite_lower_priority"

    @classmethod
    def from_cli(cls, value: str | None) -> VideoModel | None:
        """将 CLI 别名映射为模型枚举；``None`` 表示沿用 UI 默认模型。"""
        if value is None:
            return None
        key = normalize_model_key(value)
        if key not in _VIDEO_MODEL_FROM_CLI:
            msg = (
                f"Unknown video model {value!r}; choose from "
                f"{sorted(MODEL_LABELS.values())}"
            )
            raise ValueError(
                msg,
            )
        return _VIDEO_MODEL_FROM_CLI[key]


#: 视频编辑默认及支持模型（仅 Omni 1.2 Flash 支持 V2V）
EDIT_DEFAULT_MODEL: VideoModel = VideoModel.OMNI_1_2_FLASH
EDIT_SUPPORTED_MODELS: frozenset[VideoModel] = frozenset({VideoModel.OMNI_1_2_FLASH})
#: 视频编辑参考图上限（服务端 entry[8] 超出后静默截断）
MAX_EDIT_REFERENCE_IMAGES = 5


MODEL_LABELS: Mapping[VideoModel, str] = MappingProxyType(
    {
        VideoModel.OMNI_1_2_FLASH: "Omni 1.2 Flash",
        VideoModel.VEO_3_1_LITE: "Veo 3.1 - Lite",
        VideoModel.VEO_3_1_LITE_LOWER_PRIORITY: "Veo 3.1 - Lite [Lower Priority]",
    },
)

# 供 CLI 别名映射及模型列表枚举复用
_VIDEO_MODEL_FROM_CLI: dict[str, VideoModel] = {
    "omni_1_2_flash": VideoModel.OMNI_1_2_FLASH,
    "omni_1_2": VideoModel.OMNI_1_2_FLASH,
    "omni": VideoModel.OMNI_1_2_FLASH,
    "flash": VideoModel.OMNI_1_2_FLASH,
    "macaron_cookie": VideoModel.OMNI_1_2_FLASH,
    "veo_3_1_lite": VideoModel.VEO_3_1_LITE,
    "veo_lite": VideoModel.VEO_3_1_LITE,
    "lite": VideoModel.VEO_3_1_LITE,
    "veo_3_1_lite_lower_priority": VideoModel.VEO_3_1_LITE_LOWER_PRIORITY,
    "veo_3_1_lite_low_priority": VideoModel.VEO_3_1_LITE_LOWER_PRIORITY,
    "veo_lite_lp": VideoModel.VEO_3_1_LITE_LOWER_PRIORITY,
    "lite_lp": VideoModel.VEO_3_1_LITE_LOWER_PRIORITY,
    "lower_priority": VideoModel.VEO_3_1_LITE_LOWER_PRIORITY,
}


class Aspect(StrEnum):
    PORTRAIT = "portrait"
    LANDSCAPE = "landscape"

    def wire(self) -> str:
        return f"VIDEO_ASPECT_RATIO_{self.value.upper()}"

    @classmethod
    def from_cli(cls, value: str) -> Aspect:
        mapping = {"9:16": cls.PORTRAIT, "16:9": cls.LANDSCAPE}
        if value not in mapping:
            msg = f"Unsupported aspect ratio {value!r}; choose from {sorted(mapping)}"
            raise ValueError(msg)
        return mapping[value]


# 各模型 R2V 参考图上限（0 表示不支持 R2V）
MAX_REFERENCE_IMAGES = 10
_VIDEO_REFERENCE_CAP: Mapping[VideoModel, int] = MappingProxyType(
    {
        VideoModel.OMNI_1_2_FLASH: 10,
        VideoModel.VEO_3_1_LITE: 3,
        VideoModel.VEO_3_1_LITE_LOWER_PRIORITY: 3,
    },
)


_VIDEO_WIRE_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_]{2,63}$")


def resolve_video_model(
    value: str | None, *, catalog: ModelCatalog | None = None
) -> VideoModel | str | None:
    """Resolve CLI alias or live catalog video family/key; passes through new server names."""
    if value is None:
        return None
    key = normalize_model_key(value)
    if key in _VIDEO_MODEL_FROM_CLI:
        return _VIDEO_MODEL_FROM_CLI[key]

    if catalog is not None:
        spec = catalog.find_video_model(value)
        if spec is not None:
            try:
                return VideoModel(spec.family_id)
            except ValueError:
                return spec.family_id
        if _VIDEO_WIRE_KEY_RE.fullmatch(value.strip()):
            return value.strip()
        avail = sorted({m.label for m in catalog.video_models if m.enabled})
        raise ValueError(f"Unknown video model {value!r}; choose from {avail}")

    if _VIDEO_WIRE_KEY_RE.fullmatch(value.strip()):
        return value.strip()
    msg = (
        f"Unknown video model {value!r}; choose from "
        f"{sorted(MODEL_LABELS.values())}"
    )
    raise ValueError(msg)


def reference_cap_for(
    model: VideoModel | str, *, catalog: ModelCatalog | None = None
) -> int:
    """返回模型允许的 R2V 参考图上限（0 表示不支持 R2V；未知模型回退到 MAX_REFERENCE_IMAGES）。"""
    if catalog is not None:
        key = model.value if isinstance(model, VideoModel) else model
        spec = catalog.find_video_model(key)
        if spec is not None:
            return spec.ref_cap
    if isinstance(model, VideoModel):
        return _VIDEO_REFERENCE_CAP.get(model, MAX_REFERENCE_IMAGES)
    try:
        return _VIDEO_REFERENCE_CAP.get(VideoModel(model), MAX_REFERENCE_IMAGES)
    except ValueError:
        return MAX_REFERENCE_IMAGES


VIDEO_DURATION_CHOICES: tuple[int, ...] = tuple(range(3, 16))


def duration_choices_for(
    model: VideoModel | str | None, *, catalog: ModelCatalog | None = None
) -> tuple[int, ...]:
    if catalog is not None and model is not None:
        key = model.value if isinstance(model, VideoModel) else model
        spec = catalog.find_video_model(key)
        if spec is not None and spec.durations:
            return spec.durations
    if model is VideoModel.OMNI_1_2_FLASH or model is None:
        return VIDEO_DURATION_CHOICES
    if isinstance(model, str) and not isinstance(model, VideoModel):
        return VIDEO_DURATION_CHOICES
    return (4, 6, 8)


def max_duration_for(
    model: VideoModel | str, *, catalog: ModelCatalog | None = None
) -> int:
    return max(duration_choices_for(model, catalog=catalog))


#: Omni 1.2 保留尾帧的最大时长（超出后 Flow 会丢弃尾帧按单首帧计费）
OMNI_1_2_END_FRAME_MAX_S = 10


def validate_duration_for_model(
    model: VideoModel | str | None,
    duration: object,
    *,
    end_frame: bool = False,
    catalog: ModelCatalog | None = None,
) -> None:
    """校验模型支持的时长及 Omni 1.2 尾帧时长上限。"""
    if duration is None:
        return
    if isinstance(duration, bool) or not isinstance(duration, (int, str)):
        raise ValueError(
            f"duration must be an integer number of seconds, got {duration}"
        )
    try:
        seconds = int(duration)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"duration must be an integer number of seconds, got {duration}"
        ) from exc
    choices = duration_choices_for(model, catalog=catalog)
    if seconds not in choices:
        model_label = (
            MODEL_LABELS.get(model, model.value)
            if isinstance(model, VideoModel)
            else model
        )
        name = (
            f"model {model_label!r}"
            if model_label is not None
            else "an unspecified model"
        )
        if seconds > max(choices):
            raise ValueError(
                f"{name} caps at {max(choices)}s; duration {seconds} "
                "is only available for 'Omni 1.2 Flash'"
            )
        raise ValueError(
            f"duration must be one of {list(choices)} seconds for {name}, got {duration}. "
            "Use 'Omni 1.2 Flash' for any integer duration 3–15."
        )
    if (
        end_frame
        and (model is VideoModel.OMNI_1_2_FLASH or model == "macaron_cookie")
        and seconds > OMNI_1_2_END_FRAME_MAX_S
    ):
        raise ValueError(
            f"model 'Omni 1.2 Flash' keeps an end frame only up to "
            f"{OMNI_1_2_END_FRAME_MAX_S}s; at {seconds}s Flow drops the end frame and bills "
            f"a start-only clip. Use a duration of {OMNI_1_2_END_FRAME_MAX_S} or "
            "less, or drop the end frame."
        )


_MEDIA_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


def is_media_uuid(value: str) -> bool:
    return _MEDIA_UUID_RE.fullmatch(value) is not None


def aspect_choices() -> dict[str, str]:
    return {
        "9:16": Aspect.PORTRAIT.wire(),
        "16:9": Aspect.LANDSCAPE.wire(),
    }


@dataclass(frozen=True)
class GenerateVideoRequest:
    """单次视频生成请求；``__post_init__`` 仅校验结构与能力边界，不检查磁盘文件存在性。"""

    prompt: str
    mode: Mode = Mode.T2V
    aspect: Aspect = Aspect.PORTRAIT
    tier: Tier = Tier.FAST  # 仅对 T2V 生效
    model: VideoModel | str | None = None  # None 表示沿用 Flow UI 默认模型
    duration: int | None = None
    count: int = 1
    seed: int | None = None
    start_image: Path | None = None
    start_image_ref_id: str | None = None
    end_image: Path | None = None
    end_image_ref_id: str | None = None
    start_image_ref_display_name: str = ""
    end_image_ref_display_name: str = ""
    start_image_ref_local_path: Path | None = None
    end_image_ref_local_path: Path | None = None
    start_image_ref_local_sha256: str = ""
    end_image_ref_local_sha256: str = ""
    # 媒体选择器按项目显示名匹配（非项目 ID）
    project_name: str | None = None
    reference_images: tuple[Path, ...] = ()
    ref_names: tuple[str, ...] = ()
    reference_entities: tuple[str, ...] = ()
    reference_entity_names: tuple[str, ...] = ()
    reference_audio: str | None = None
    resolution: str | None = None  # "360p" / "720p"，仅 Omni 模型支持
    max_credits: int | None = None

    def __post_init__(self) -> None:
        self._validate_prompt()
        if self.max_credits is not None and self.max_credits < 0:
            raise ValueError("max_credits must be >= 0")
        self._validate_duration()
        self._validate_resolution()
        self._validate_count()
        self._validate_frame_ref_ids()
        self._validate_mode_symmetry()
        self._validate_r2v_caps()
        self._validate_model_capabilities()
        self._validate_seed()

    def _validate_resolution(self) -> None:
        if self.resolution is not None and self.resolution not in ("360p", "720p"):
            msg = f"resolution must be '360p' or '720p', got {self.resolution!r}"
            raise ValueError(msg)

    def _has_frame_input(self) -> bool:
        return any(
            (
                self.start_image,
                self.start_image_ref_id,
                self.end_image,
                self.end_image_ref_id,
            )
        )

    def _validate_model_capabilities(self) -> None:
        """在请求构造期拦截模型不支持的时长/尾帧组合。"""
        if self.model is None:
            return
        has_end = self.mode is Mode.I2V and any((self.end_image, self.end_image_ref_id))
        validate_duration_for_model(self.model, self.duration, end_frame=has_end)

    def _validate_frame_ref_ids(self) -> None:
        for slot, ref_id, display_name, local_path, local_sha256, alternatives in (
            (
                "start",
                self.start_image_ref_id,
                self.start_image_ref_display_name,
                self.start_image_ref_local_path,
                self.start_image_ref_local_sha256,
                (self.start_image,),
            ),
            (
                "end",
                self.end_image_ref_id,
                self.end_image_ref_display_name,
                self.end_image_ref_local_path,
                self.end_image_ref_local_sha256,
                (self.end_image,),
            ),
        ):
            if display_name and ref_id is None:
                msg = f"{slot}_image_ref_display_name requires {slot}_image_ref_id"
                raise ValueError(msg)
            if local_path is not None and ref_id is None:
                msg = f"{slot}_image_ref_local_path requires {slot}_image_ref_id"
                raise ValueError(msg)
            if local_path is not None and not local_sha256:
                msg = f"{slot}_image_ref_local_path requires {slot}_image_ref_local_sha256"
                raise ValueError(msg)
            if local_sha256 and local_path is None:
                msg = f"{slot}_image_ref_local_sha256 requires {slot}_image_ref_local_path"
                raise ValueError(msg)
            if ref_id is None:
                continue
            if not is_media_uuid(ref_id):
                msg = f"{slot}_image_ref_id {ref_id!r} is not a valid media UUID"
                raise ValueError(msg)
            if any(alt is not None for alt in alternatives):
                msg = f"at most one of {slot}_image or {slot}_image_ref_id may be set"
                raise ValueError(msg)

    def _validate_prompt(self) -> None:
        if not self.prompt.strip():
            msg = "prompt must not be empty"
            raise ValueError(msg)

    def _validate_duration(self) -> None:
        if self.duration is not None and type(self.duration) is not int:
            raise ValueError("duration must be an integer number of seconds")
        validate_duration_for_model(self.model, self.duration)

    def _validate_count(self) -> None:
        if not (1 <= self.count <= 4):
            msg = f"count must be 1-4, got {self.count}"
            raise ValueError(msg)

    def _validate_i2v_symmetry(self) -> None:
        if self.start_image is None and self.start_image_ref_id is None:
            msg = "I2V request requires start_image or start_image_ref_id"
            raise ValueError(msg)
        if self.reference_images or self.ref_names or self.reference_entities:
            msg = "I2V request must not carry reference_images, ref_names, or reference_entities"
            raise ValueError(msg)

    def _validate_r2v_symmetry(self) -> None:
        if (
            not self.reference_images
            and not self.ref_names
            and not self.reference_entities
            and self.reference_audio is None
        ):
            msg = (
                "R2V request requires reference_images, ref_names, "
                "reference_entities, or reference_audio"
            )
            raise ValueError(msg)
        if self._has_frame_input():
            msg = "R2V request must not carry start/end images"
            raise ValueError(msg)

    def _validate_mode_symmetry(self) -> None:
        if self.mode is Mode.T2V and (
            self._has_frame_input() or self.reference_images or self.ref_names
        ):
            msg = "T2V request must not carry image inputs"
            raise ValueError(msg)
        if self.mode is Mode.I2V:
            self._validate_i2v_symmetry()
        if self.mode is Mode.R2V:
            self._validate_r2v_symmetry()

    def _validate_r2v_caps(self) -> None:
        if len(self.reference_images) + len(self.ref_names) > MAX_REFERENCE_IMAGES:
            msg = f"at most {MAX_REFERENCE_IMAGES} reference images"
            raise ValueError(msg)
        if self.mode is Mode.R2V and self.model is not None:
            cap = reference_cap_for(self.model)
            if cap == 0:
                msg = f"{self.model} does not support R2V (reference-to-video)"
                raise ValueError(msg)
            total_img_refs = len(self.reference_images) + len(self.ref_names)
            if total_img_refs > cap:
                msg = (
                    f"{self.model} allows at most {cap} reference image(s); "
                    f"got {total_img_refs}"
                )
                raise ValueError(
                    msg,
                )
            total_refs = total_img_refs + len(self.reference_entities)
            if total_refs > cap:
                msg = (
                    f"reference cap exceeded: {total_refs} refs (images+entities) "
                    f"> {cap} for {self.model}"
                )
                raise ValueError(msg)

    def _validate_seed(self) -> None:
        if self.seed is not None and not (0 <= self.seed <= 2**31 - 1):
            msg = "seed out of range"
            raise ValueError(msg)


@dataclass(frozen=True)
class EditVideoRequest:
    """单次视频编辑（V2V）请求，支持本地 ``source_video`` 或已有 ``source_media_id``。"""

    prompt: str
    source_video: Path | None = None
    source_media_id: str | None = None
    reference_images: tuple[Path, ...] = ()
    model: VideoModel | None = None
    aspect: Aspect | None = None
    resolution: str | None = None
    max_credits: int | None = None

    def __post_init__(self) -> None:
        if not self.prompt.strip():
            msg = "prompt must not be empty"
            raise ValueError(msg)
        if (self.source_video is None) == (self.source_media_id is None):
            msg = "exactly one of source_video or source_media_id must be provided"
            raise ValueError(msg)
        if self.source_media_id is not None and not is_media_uuid(self.source_media_id):
            msg = f"source_media_id {self.source_media_id!r} is not a valid Flow media UUID"
            raise ValueError(msg)
        if self.max_credits is not None and (
            isinstance(self.max_credits, bool) or self.max_credits < 0
        ):
            msg = "max_credits must be >= 0"
            raise ValueError(msg)
        if self.resolution is not None and self.resolution not in ("360p", "720p"):
            msg = f"resolution must be '360p' or '720p', got {self.resolution!r}"
            raise ValueError(msg)
        if self.model is not None and self.model not in EDIT_SUPPORTED_MODELS:
            supported = ", ".join(sorted(m.value for m in EDIT_SUPPORTED_MODELS))
            msg = f"video edit supports only Omni models ({supported}), got {self.model.value!r}"
            raise ValueError(msg)
        if len(self.reference_images) > MAX_EDIT_REFERENCE_IMAGES:
            msg = (
                f"video edit allows at most {MAX_EDIT_REFERENCE_IMAGES} reference image(s) "
                f"(Flow silently truncates jIps6 beyond {MAX_EDIT_REFERENCE_IMAGES}); "
                f"got {len(self.reference_images)}"
            )
            raise ValueError(msg)


@dataclass(frozen=True)
class VideoStatus:
    """在途视频生成任务的轮询状态。"""

    media_id: str
    status: str
    failure_reasons: tuple[str, ...] = ()
    error_message: str | None = None

    @property
    def is_terminal(self) -> bool:
        return self.status in {
            "MEDIA_GENERATION_STATUS_SUCCESSFUL",
            "MEDIA_GENERATION_STATUS_FAILED",
        }

    @property
    def succeeded(self) -> bool:
        return self.status == "MEDIA_GENERATION_STATUS_SUCCESSFUL"


@dataclass(frozen=True)
class VideoStarted:
    """轮询完成前即触发的已提交视频任务标识。"""

    media_id: str
    project_id: str | None = None
    flow_operation_id: str | None = None
    #: Flow workflow ID（与 flow_operation_id 不同）
    workflow_id: str | None = None


@dataclass(frozen=True)
class VideoResult:
    """视频生成最终结果；``download=False`` 或失败时 ``local_path`` 为 None。"""

    status: VideoStatus
    local_path: Path | None
    project_id: str | None = None
    flow_operation_id: str | None = None
    workflow_id: str | None = None
    quoted_credits: int | None = None
    #: ``"direct_http"`` 或 ``None``（UI 路径）
    transport: str | None = None
    #: ``"headless"`` / ``"headed"`` 或 ``None``
    visibility: str | None = None
    retried: bool = False
    #: 直接路径实际发送的请求（UI 路径为 None）
    sent_request: GenerateVideoRequest | None = None
    local_paths: tuple[Path, ...] = ()
    media_ids: tuple[str, ...] = ()
    workflow_ids: tuple[str, ...] = ()

    @property
    def route(self) -> str:
        return "direct" if self.transport == "direct_http" else "ui"


VideoStartedCallback = Callable[[VideoStarted], Awaitable[None] | None]
