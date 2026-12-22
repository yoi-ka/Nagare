"""内存任务管理与单 profile 串行锁（不依赖本地 SQLite）。"""

import asyncio
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from core import (
    GFlowError,
    RateLimitError,
    bind_contextvars,
    exit_code_for,
    get_logger,
    is_retryable,
    outcome_members,
    redact_error_detail,
)
from flow.schemas import GenerationCheckpoint

log = get_logger(__name__)

# 同名 profile 同一时间只允许一个 Flow 浏览器会话运行
_PROFILE_LOCKS: dict[str, asyncio.Lock] = {}

_BUCKET_CAPACITY = 8
_BUCKET_REFILL_RATE = 1 / 20  # 每 20 秒补充 1 个令牌


class TokenBucket:
    """生成操作共享的令牌桶限流器。"""

    def __init__(
        self, capacity: int = _BUCKET_CAPACITY, refill_rate: float = _BUCKET_REFILL_RATE
    ) -> None:
        self._capacity = capacity
        self._tokens = float(capacity)
        self._refill_rate = refill_rate
        self._last_refill = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self) -> float | None:
        """获取一个令牌；成功返回 None，受限时返回需等待的秒数。"""
        async with self._lock:
            now = time.monotonic()
            elapsed = now - self._last_refill
            self._tokens = min(
                self._capacity, self._tokens + elapsed * self._refill_rate
            )
            self._last_refill = now

            if self._tokens >= 1.0:
                self._tokens -= 1.0
                return None
            return max(0.0, (1.0 - self._tokens) / self._refill_rate)


generation_rate_limiter = TokenBucket()


async def enforce_generation_rate_limit(operation: str) -> None:
    """校验生成限流，超限时抛出带 retry_after 的 RateLimitError。"""
    wait_s = await generation_rate_limiter.acquire()
    if wait_s is None:
        return
    log.warning("service.rate_limited", operation=operation, retry_after=round(wait_s, 1))
    raise RateLimitError(
        "Generation rate limit reached (token bucket: capacity 8, "
        "refill 1 per 20 s). Please wait before making another request.",
        status=429,
        retry_after=round(wait_s, 1),
    )


def profile_lock(profile: str) -> asyncio.Lock:
    """获取指定 profile 对应的进程内异步互斥锁。"""
    lock = _PROFILE_LOCKS.get(profile)
    if lock is None:
        lock = asyncio.Lock()
        _PROFILE_LOCKS[profile] = lock
    return lock


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def error_payload_for(exc: Exception) -> dict[str, Any]:
    """将异常转为脱敏的 problem-details 错误载荷。"""
    if isinstance(exc, GFlowError):
        payload = dict(exc.to_problem_details())
        payload["exit_code"] = exit_code_for(exc)
        payload["retryable"] = is_retryable(exc)
        payload.setdefault("status", 500)
        if "detail" in payload:
            payload["detail"] = redact_error_detail(str(payload["detail"]))
        return payload
    return {
        "type": type(exc).__name__,
        "title": "Unknown Error",
        "status": 500,
        "detail": redact_error_detail(str(exc)),
        "class": f"{type(exc).__module__}.{type(exc).__qualname__}",
        "exit_code": 1,
        **outcome_members("maybe", "none"),
    }


@dataclass
class TaskRecord:
    """进程内生成任务状态记录。"""

    task_id: str
    profile_name: str
    task_type: str
    status: str = "pending"
    created_at: str = field(default_factory=_utc_now)
    updated_at: str = field(default_factory=_utc_now)
    may_have_spent: bool = False
    cancel_requested: bool = False
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    media_id: str | None = None
    project_id: str | None = None
    warnings: list[dict[str, Any]] = field(default_factory=list)


TaskRunner = Callable[
    [TaskRecord, Callable[[GenerationCheckpoint], None]],
    Awaitable[dict[str, Any]],
]


class TaskManager:
    """管理生成任务的入队、后台执行、取消与结果查询。"""

    def __init__(self) -> None:
        self._tasks: dict[str, TaskRecord] = {}
        self._detached: dict[str, asyncio.Task[None]] = {}

    def get(self, task_id: str) -> TaskRecord | None:
        return self._tasks.get(task_id)

    async def submit(
        self,
        *,
        profile: str,
        task_type: str,
        runner: TaskRunner,
        wait: bool = True,
    ) -> dict[str, Any]:
        """提交任务：wait=True 时等待完成并返回结果，wait=False 时后台执行并返回句柄。"""
        task_id = str(uuid.uuid4())
        record = TaskRecord(task_id=task_id, profile_name=profile, task_type=task_type)
        self._tasks[task_id] = record

        if not wait:
            bg = asyncio.create_task(self._run_detached(record, runner))
            self._detached[task_id] = bg

            def _done(done_task: asyncio.Task[None]) -> None:
                self._detached.pop(task_id, None)
                if done_task.cancelled():
                    self._mark_interrupted(record, "cancelled")

            bg.add_done_callback(_done)
            log.info(
                "task.enqueued", task_id=task_id, task_type=task_type, profile=profile
            )
            return {
                "status": "pending",
                "task_id": task_id,
                "task_type": task_type,
            }

        await self._execute(record, runner)
        return self.payload_for(record)

    async def _run_detached(self, task: TaskRecord, runner: TaskRunner) -> None:
        log.info(
            "task.detached_started", task_id=task.task_id, profile=task.profile_name
        )
        try:
            await self._execute(task, runner)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error(
                "task.detached_failed",
                task_id=task.task_id,
                error_class=type(exc).__name__,
            )
            self._mark_interrupted(task, "crashed")

    async def _execute(self, task: TaskRecord, runner: TaskRunner) -> None:
        async with profile_lock(task.profile_name):
            if task.cancel_requested:
                self._mark_interrupted(task, "cancelled")
                return

            task.status = "processing"
            task.updated_at = _utc_now()

            safe_id = re.sub(r"[^\w-]", "-", task.task_id)[:40] or "task"
            bind_contextvars(
                correlation_id=f"wk-{safe_id}",
                cli_command=f"worker {task.task_type}",
            )
            log.info(
                "task.processing",
                task_id=task.task_id,
                task_type=task.task_type,
                profile=task.profile_name,
            )

            def on_checkpoint(cp: GenerationCheckpoint) -> None:
                if cp.phase == "submit_refused":
                    task.may_have_spent = False
                    return
                if cp.phase == "submit_attempted":
                    if task.cancel_requested:
                        raise GFlowError(
                            detail="Aborted by Nagare before it was submitted."
                        )
                    task.may_have_spent = True
                    return
                task.may_have_spent = True
                if cp.media_ids:
                    task.media_id = cp.media_ids[0]

            try:
                result = await runner(task, on_checkpoint)
            except asyncio.CancelledError:
                self._mark_interrupted(task, "cancelled")
                log.info("task.cancelled", task_id=task.task_id, status=task.status)
                raise
            except Exception as exc:
                log.exception(
                    "task.failed",
                    task_id=task.task_id,
                    task_type=task.task_type,
                    exc_info=exc,
                )
                err = error_payload_for(exc)
                if not isinstance(exc, GFlowError) and task.may_have_spent:
                    task.status = "indeterminate"
                    err.update(outcome_members("maybe", "reconcile"))
                else:
                    task.status = "failed"
                task.error = err
                task.updated_at = _utc_now()
                return

            task.result = result
            task.media_id = result.get("media_id") or task.media_id
            task.project_id = result.get("project_id") or task.project_id
            task.status = "completed"
            task.updated_at = _utc_now()
            log.info(
                "task.completed",
                task_id=task.task_id,
                media_id=task.media_id,
            )

    def _mark_interrupted(self, task: TaskRecord, reason: str) -> None:
        if task.status not in ("pending", "processing"):
            return
        if task.may_have_spent:
            task.status = "abandoned" if reason == "cancelled" else "indeterminate"
            task.error = {"reason": reason, **outcome_members("maybe", "reconcile")}
        else:
            task.status = "cancelled" if reason == "cancelled" else "failed"
            task.error = {"reason": reason, **outcome_members("no", "retry")}
        task.updated_at = _utc_now()

    async def cancel(self, task_id: str, *, timeout: float = 10.0) -> TaskRecord | None:
        task = self._tasks.get(task_id)
        if task is None:
            return None
        task.cancel_requested = True
        self._mark_interrupted(task, "cancelled")
        running = self._detached.get(task_id)
        log.info(
            "task.cancel_requested",
            task_id=task_id,
            running=running is not None,
            status=task.status,
        )
        if running is not None:
            running.cancel()
            await asyncio.wait({running}, timeout=timeout)
        return task

    async def drain(self, *, timeout: float = 10.0) -> None:
        """取消所有后台任务并等待收敛。"""
        tasks = list(self._detached.values())
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=timeout)

    def payload_for(self, task: TaskRecord) -> dict[str, Any]:
        """构建任务完成或失败的统一返回载荷。"""
        if task.status == "completed" and task.result is not None:
            out: dict[str, Any] = {
                "status": "completed",
                "task_id": task.task_id,
                **task.result,
            }
            if task.warnings:
                out["warnings"] = list(task.warnings)
            return out

        failed: dict[str, Any] = {
            "status": "failed",
            "task_id": task.task_id,
            "error": task.error
            or {
                "detail": f"Task ended in unexpected status {task.status!r}",
                **outcome_members("maybe", "reconcile"),
            },
        }
        if task.media_id:
            failed["media_id"] = task.media_id
        if task.project_id:
            failed["project_id"] = task.project_id
        if task.status in ("pending", "processing"):
            failed["task_status"] = task.status
        if task.warnings:
            failed["warnings"] = list(task.warnings)
        return failed


task_manager = TaskManager()
