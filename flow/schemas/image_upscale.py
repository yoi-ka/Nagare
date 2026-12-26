"""图片放大请求值对象（纯数据模块，无 I/O）。"""

from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType

from core import UUID_RE

__all__ = [
    "TargetResolution",
    "UpsampleImageRequest",
]


class TargetResolution(StrEnum):
    """放大目标分辨率枚举（1K 为原图无需放大；4K 需 Ultra 订阅）。"""

    RES_2K = "UPSAMPLE_IMAGE_RESOLUTION_2K"
    RES_4K = "UPSAMPLE_IMAGE_RESOLUTION_4K"

    @classmethod
    def from_cli(cls, cli: str) -> TargetResolution:
        """将 CLI 分辨率字符串（``"2k"`` / ``"4k"``）映射为枚举，拒绝 ``"1k"``。"""
        key = cli.strip().lower()
        if key == "1k":
            msg = (
                "1k is the original image, not an upscale target; "
                "download the original instead, or choose 2k or 4k"
            )
            raise ValueError(msg)
        if key not in _RESOLUTION_FROM_CLI:
            choices = sorted(_RESOLUTION_FROM_CLI)
            msg = f"Unsupported upscale resolution {cli!r}; choose from {choices}"
            raise ValueError(msg)
        return _RESOLUTION_FROM_CLI[key]


_RESOLUTION_FROM_CLI: MappingProxyType[str, TargetResolution] = MappingProxyType(
    {
        "2k": TargetResolution.RES_2K,
        "4k": TargetResolution.RES_4K,
    }
)


@dataclass(frozen=True)
class UpsampleImageRequest:
    """单次图片放大请求；``project_id`` 为图片所属项目。"""

    media_id: str
    project_id: str
    target_resolution: TargetResolution

    def __post_init__(self) -> None:
        if not UUID_RE.fullmatch(self.media_id):
            msg = (
                f"UpsampleImageRequest.media_id must be a bare UUID "
                f"(8-4-4-4-12 hex, no whitespace); got {self.media_id!r}"
            )
            raise ValueError(msg)
        if not UUID_RE.fullmatch(self.project_id):
            msg = (
                f"UpsampleImageRequest.project_id must be a bare UUID "
                f"(8-4-4-4-12 hex, no whitespace); got {self.project_id!r}"
            )
            raise ValueError(msg)
