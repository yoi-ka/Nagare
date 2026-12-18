"""Flow API 请求与响应的不可变类型化 DTO 与解析器。"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, cast

from core import GFlowError

GenerationPhase = Literal["submit_attempted", "remote_started", "submit_refused"]


@dataclass(frozen=True)
class GenerationCheckpoint:
    """生成提交边界发出的阶段观测记录（仅含句柄 ID 与阶段，不含敏感数据）。"""

    phase: GenerationPhase
    operation_id: str | None = None
    media_ids: tuple[str, ...] = ()
    workflow_ids: tuple[str, ...] = ()


# 生成阶段边界的同步观察者回调
GenerationCheckpointObserver = Callable[[GenerationCheckpoint], None]


@dataclass(frozen=True)
class CreditsInfo:
    """从 ``nzlxg`` 响应解析的 Flow 积分余额（可空 tier 字段保留以兼容既有 JSON 结构）。"""

    credits: int
    subscription_credits: int | None = None
    user_paygate_tier: str | None = None
    service_tier: str | None = None
    sku: str | None = None

    @property
    def tier_code(self) -> int | None:
        if self.service_tier is not None and self.service_tier.isdigit():
            return int(self.service_tier)
        return None

    @classmethod
    def from_wire(cls, payload: object) -> CreditsInfo:
        """解析 ``nzlxg`` 响应中的积分余额、订阅积分与 service_tier。"""
        items = cast("list[object]", payload) if isinstance(payload, list) else []
        value = items[0] if items else None
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            msg = "unexpected nzlxg reply shape: [0] must be a non-negative integer"
            raise ValueError(msg)
        raw_tier = items[3] if len(items) > 3 else None
        service_tier = (
            str(raw_tier)
            if isinstance(raw_tier, int)
            and not isinstance(raw_tier, bool)
            and raw_tier > 0
            else None
        )
        raw_sub = items[5] if len(items) > 5 else None
        subscription_credits = (
            raw_sub
            if isinstance(raw_sub, int) and not isinstance(raw_sub, bool)
            else None
        )
        return cls(
            credits=value,
            subscription_credits=subscription_credits,
            service_tier=service_tier,
        )


@dataclass(frozen=True)
class ProjectInfo:
    """Flow 项目信息。"""

    project_id: str
    title: str


@dataclass(frozen=True)
class GeneratedImage:
    """单张生成图片的结果 DTO。"""

    media_name: str
    workflow_id: str
    seed: int
    prompt: str
    model_name_type: str | None
    aspect_ratio: str
    fife_url: str  # CDN URL（约 6 小时过期）
    dimensions: tuple[int, int]
    media_generation_id: str | None = None
    # 来自响应 workflows[] 的可检索显示名称
    display_name: str | None = None
    transport: str | None = None  # "direct_http" 或 None（默认 UI 路径）
    visibility: str | None = None
    retried: bool = False

    @property
    def route(self) -> str:
        return "direct" if self.transport == "direct_http" else "ui"

    @property
    def is_signed_url(self) -> bool:
        return "Signature=" in self.fife_url


@dataclass(frozen=True)
class BatchSubmissionResult:
    """批量图片生成中单条 prompt 的提交结果。"""

    status: Literal["ok", "fail"]
    project_id: str
    prompt_idx: int
    prompt_hash: str
    images: tuple[GeneratedImage, ...] = ()
    error: GFlowError | None = None
