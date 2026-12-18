"""Flow 传输策略协议定义。"""

from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from playwright.async_api import Page

from .dto import (
    GeneratedImage,
    GenerationCheckpointObserver,
)
from .image import GenerateImageRequest
from .video import (
    EditVideoRequest,
    GenerateVideoRequest,
    VideoResult,
    VideoStartedCallback,
)


@dataclass(frozen=True, slots=True)
class TransportSetup:
    """客户端传递给传输层的输出与存储配置记录。"""

    out_dir: Path | None = None
    #: 调试截图目录，None 表示关闭
    output_dir: Path | None = None
    #: 视频本地下载目录


@runtime_checkable
class SupportsTransportSetup(Protocol):
    """支持通过 ``apply_setup`` 接收输出与存储配置的传输协议。"""

    def apply_setup(self, config: TransportSetup) -> None: ...


@runtime_checkable
class SupportsQuiesce(Protocol):
    """支持在浏览器重启前排空在途请求的传输协议。"""

    def quiesce(self) -> AbstractAsyncContextManager[None]: ...


class FlowTransportStrategy(Protocol):
    """Flow API 传输策略协议（生命周期：setup -> generate_images/refresh_auth -> teardown）。"""

    name: str

    async def setup(self, profile_dir: Path, *, page: Page | None = None) -> None:
        """幂等初始化传输层；传入已有 ``page`` 时可复用以避免 Chromium profile 锁冲突。"""
        ...

    async def refresh_auth(self) -> None:
        """刷新认证状态，失败时必须抛出 AuthExpiredError。"""
        ...

    async def generate_images(
        self,
        *,
        project_id: str | None,
        request: GenerateImageRequest,
    ) -> list[GeneratedImage]:
        """执行图片生成。"""
        ...

    async def teardown(self) -> None:
        """幂等释放传输层资源。"""
        ...


@runtime_checkable
class VideoCapableTransport(Protocol):
    """支持视频生成的传输混入协议。"""

    async def generate_video(
        self,
        *,
        request: GenerateVideoRequest,
        project_id: str | None = None,
        out_dir: Path | None,
        poll_timeout_s: float,
        download: bool,
        on_started: VideoStartedCallback | None = None,
    ) -> VideoResult:
        """生成视频并返回结果。"""
        raise NotImplementedError


@runtime_checkable
class VideoEditCapableTransport(Protocol):
    """支持视频编辑（V2V）的传输混入协议。"""

    async def edit_video(  # noqa: PLR0913
        self,
        *,
        request: EditVideoRequest,
        project_id: str,
        out_dir: Path | None,
        poll_timeout_s: float,
        download: bool,
        on_started: VideoStartedCallback | None = None,
        on_checkpoint: GenerationCheckpointObserver | None = None,
    ) -> VideoResult:
        """驱动 Flow 视频编辑 UI 并返回生成片段。"""
        raise NotImplementedError
