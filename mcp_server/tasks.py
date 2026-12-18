"""MCP Tasks 扩展（SEP-2663 tasks/get 与 tasks/cancel）。"""

import json
from typing import Any

from mcp.server.extension import Extension, MethodBinding
from mcp.shared.exceptions import MCPError
from mcp.types import (
    INVALID_PARAMS,
    CallToolResult,
    CancelTaskRequestParams,
    GetTaskRequestParams,
    TaskStatus,
    TextContent,
)

from services import TaskRecord, flow_service


def _mcp_status(task: TaskRecord) -> TaskStatus:
    # SEP-2663 将失败的工具执行归为 completed（通过 isError 区分）
    if task.status in ("cancelled", "abandoned"):
        return "cancelled"
    if task.status in ("failed", "indeterminate"):
        return (
            "cancelled"
            if (task.error or {}).get("reason") == "cancelled"
            else "completed"
        )
    if task.status == "completed":
        return "completed"
    return "working"


def _status_message(task: TaskRecord) -> str | None:
    if task.status == "indeterminate":
        return "Stopped or failed after submit; a credit may have been spent. Check the Flow project."
    if task.status == "abandoned":
        return (
            "Cancelled after a Nagare worker had submitted it: Flow cannot cancel it, so it "
            "may still run and be charged (a credit may have been spent). Check the Flow project."
        )
    if task.status == "cancelled":
        return "Cancelled before it was submitted to Flow; nothing was charged."
    return None


class TasksExtension(Extension):
    """处理 SEP-2663 tasks/get 与 tasks/cancel 的 MCP 扩展。"""

    identifier = "io.modelcontextprotocol/tasks"

    def _get_task(self, task_id: str) -> TaskRecord:
        task = flow_service.get_task(task_id)
        if task is None:
            raise MCPError(INVALID_PARAMS, f"Task not found: {task_id}")
        return task

    def methods(self) -> list[MethodBinding]:
        return [
            MethodBinding(
                method="tasks/get",
                params_type=GetTaskRequestParams,
                handler=self._handle_get_task,
            ),
            MethodBinding(
                method="tasks/cancel",
                params_type=CancelTaskRequestParams,
                handler=self._handle_cancel_task,
            ),
        ]

    async def _handle_get_task(
        self, context: Any, params: GetTaskRequestParams
    ) -> dict[str, Any]:
        del context
        task = self._get_task(params.task_id)
        status = _mcp_status(task)
        reply: dict[str, Any] = {
            "taskId": task.task_id,
            "status": status,
            "createdAt": task.created_at,
            "lastUpdatedAt": task.updated_at,
            "ttlMs": None,
        }
        if (message := _status_message(task)) is not None:
            reply["statusMessage"] = message
        if status == "completed":
            reply["result"] = self._tool_result(task)
        return reply

    def _tool_result(self, task: TaskRecord) -> dict[str, Any]:
        payload = flow_service.task_payload(task)
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(payload, indent=2))],
            structured_content=payload,
            is_error=payload["status"] != "completed",
        ).model_dump(by_alias=True, mode="json", exclude_none=True)

    async def _handle_cancel_task(
        self, context: Any, params: CancelTaskRequestParams
    ) -> dict[str, Any]:
        del context
        task = await flow_service.cancel_task(params.task_id)
        if task is None:
            raise MCPError(INVALID_PARAMS, f"Task not found: {params.task_id}")
        return {}
