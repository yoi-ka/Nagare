"""视频续写（extend）请求值对象与校验（纯数据模块，无 I/O）。"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "EXTEND_MAX_DURATION",
    "EXTEND_MIN_DURATION",
    "MAX_EXTEND_REFERENCE_IMAGES",
    "ExtendStarted",
    "ExtendStartedCallback",
    "MigratedExtendRequest",
]

#: extend 参考图数量上限（entry[8]）
MAX_EXTEND_REFERENCE_IMAGES = 3
#: Omni extend 时长滑块范围
EXTEND_MIN_DURATION = 3
EXTEND_MAX_DURATION = 10

_UUID_RE = re.compile(
    r"\A[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z"
)

# Flow extend 不支持 1:1 比例
_ASPECT_WIRE = {
    "16:9": "VIDEO_ASPECT_RATIO_LANDSCAPE",
    "landscape": "VIDEO_ASPECT_RATIO_LANDSCAPE",
    "9:16": "VIDEO_ASPECT_RATIO_PORTRAIT",
    "portrait": "VIDEO_ASPECT_RATIO_PORTRAIT",
}


@dataclass(frozen=True, slots=True)
class ExtendStarted:
    """已受理的 extend 提交记录（在轮询完成前返回）。"""

    media_id: str
    workflow_id: str
    model_key: str
    unit_cost: int | None = None


ExtendStartedCallback = Callable[[ExtendStarted, str | None], None]


@dataclass(frozen=True, slots=True)
class MigratedExtendRequest:
    """``flow.google.com`` 单段视频 extend 请求 DTO。"""

    prompt: str
    source_video: Path | None = None
    source_media_id: str | None = None
    duration: int | None = None
    reference_images: tuple[Path, ...] = ()
    aspect: str | None = None
    max_credits: int | None = None

    def __post_init__(self) -> None:
        if not self.prompt.strip():
            msg = "prompt must not be empty — extend requires text input"
            raise ValueError(msg)
        if bool(self.source_video is not None) == bool(
            self.source_media_id is not None
        ):
            msg = "provide exactly one of source_video or source_media_id"
            raise ValueError(msg)
        if self.source_media_id is not None and not _UUID_RE.match(
            self.source_media_id
        ):
            msg = f"source_media_id must be a UUID, got {self.source_media_id!r}"
            raise ValueError(msg)
        if self.duration is not None and (
            isinstance(self.duration, bool)
            or not (EXTEND_MIN_DURATION <= self.duration <= EXTEND_MAX_DURATION)
        ):
            msg = (
                f"duration must be an integer between {EXTEND_MIN_DURATION} and "
                f"{EXTEND_MAX_DURATION} seconds, got {self.duration!r}"
            )
            raise ValueError(msg)
        if len(self.reference_images) > MAX_EXTEND_REFERENCE_IMAGES:
            msg = (
                f"extend accepts at most {MAX_EXTEND_REFERENCE_IMAGES} reference images "
                f"(got {len(self.reference_images)})"
            )
            raise ValueError(msg)
        if self.aspect is not None and self.aspect.lower() not in _ASPECT_WIRE:
            msg = f"unsupported aspect {self.aspect!r} for extend"
            raise ValueError(msg)
        if self.max_credits is not None and (
            isinstance(self.max_credits, bool) or self.max_credits < 0
        ):
            msg = (
                f"max_credits must be a non-negative integer, got {self.max_credits!r}"
            )
            raise ValueError(msg)
