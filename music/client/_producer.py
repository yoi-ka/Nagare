"""Flow Music 账号、模型目录、对话/工具 SSE 流与上传接口。"""

import asyncio
import mimetypes
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx

from core import NetworkError

from ._base import DEFAULT_MUSIC_MODEL, MusicHttpBase
from ._sse import SSEEvent, parse_sse


class ProducerMixin(MusicHttpBase):
    # 账号与模型目录
    async def me(self) -> dict[str, Any]:
        return await self.get("/users/me") or {}

    async def subscription(self) -> dict[str, Any]:
        return await self.get("/subscription") or {}

    async def credits(self) -> dict[str, Any]:
        return await self.get("/billing/credits") or {}

    async def models(self) -> list[dict[str, Any]]:
        return (await self.get("/models") or {}).get("models", [])

    # 会话与生成
    def client_context(self, model: str = DEFAULT_MUSIC_MODEL) -> dict[str, Any]:
        return {
            "song_queue": [],
            "selected_model": model,
            "lyrics_id_map": {},
            "ghostwriter_version": "standard",
            "onboarding_variant": None,
            "client_platform": "web",
            "clarifying_questions": {
                "supports_question_options": False,
                "supports_multi_question_options": False,
                "arm": "questionnaire",
            },
        }

    async def send_message(
        self,
        parts: list[dict[str, Any]],
        *,
        conversation_id: str | None = None,
        model: str = DEFAULT_MUSIC_MODEL,
        mode: str = "standard",
    ) -> str:
        body: dict[str, Any] = {
            "parts": parts,
            "client_context": self.client_context(model),
            "model_name": f"producer:{mode}",
            "mode": mode,
        }
        if conversation_id:
            body["conversation_id"] = conversation_id
        data = await self.post("/conversation", body)
        return str(data["job_id"])

    async def send_tool_call(
        self,
        tool_name: str,
        args: dict[str, Any],
        *,
        conversation_id: str | None = None,
        model: str = DEFAULT_MUSIC_MODEL,
    ) -> str:
        body = {
            "conversation_id": conversation_id,
            "part": {
                "tool_name": tool_name,
                "args": args,
                "tool_call_id": str(uuid.uuid4()),
                "part_kind": "tool-call",
            },
            "client_context": {
                "ghostwriter_version": "standard",
                "selected_model": model,
            },
        }
        data = await self.post("/producer/tool-call", body)
        return str(data["job_id"])

    @asynccontextmanager
    async def _open_stream(
        self, job_id: str, last_id: str
    ) -> AsyncGenerator[httpx.Response]:
        resp = await self.send(
            "GET",
            f"/messages/{job_id}/stream",
            params={"last_id": last_id, "tool_progress": "true"},
            headers={"Accept": "text/event-stream"},
            timeout=httpx.Timeout(self.timeout, read=120.0),
            stream=True,
        )
        try:
            yield resp
        finally:
            await resp.aclose()

    async def stream_job(
        self, job_id: str, *, max_reconnects: int = 5
    ) -> AsyncIterator[SSEEvent]:
        """读取任务 SSE 流，断线时自动携带 last_id 续传。"""
        last_id = "0"
        reconnects = 0
        while True:
            try:
                async with self._open_stream(job_id, last_id) as resp:
                    async for ev in parse_sse(resp.aiter_lines()):
                        if ev.id:
                            last_id = ev.id
                        yield ev
                        if ev.event == "final":
                            return
                return
            except (httpx.HTTPError, NetworkError) as exc:
                reconnects += 1
                if reconnects > max_reconnects:
                    raise NetworkError(
                        f"Lost Flow Music generation stream: {exc}",
                        route=f"flowmusic:messages/{job_id}/stream",
                    ) from exc
                await asyncio.sleep(min(2 * reconnects, 10))

    async def song_status(self, operation_id: str) -> dict[str, Any]:
        return await self.get(f"/audio-create-song-status/{operation_id}") or {}

    # 对话附件与参考音频上传
    async def upload_producer_file(self, path: Path) -> dict[str, Any]:
        """上传对话附件（图片等）至 /producer/upload，返回 id 与 url。"""
        mime = mimetypes.guess_type(path.name)[0] or "image/png"
        content = path.read_bytes()
        resp = await self.send(
            "POST",
            "/producer/upload",
            files={"file": (path.name, content, mime)},
            data={"file_type": mime},
            timeout=httpx.Timeout(120.0, connect=20.0),
        )
        return resp.json()

    async def upload_audio(self, path: Path) -> dict[str, Any]:
        mime = mimetypes.guess_type(path.name)[0] or "audio/mpeg"
        content = path.read_bytes()
        resp = await self.send(
            "POST",
            "/producer/upload-audio",
            files={"file": (path.name, content, mime)},
            data={"file_type": mime, "filename": path.name},
            timeout=httpx.Timeout(300.0, connect=20.0),
        )
        return resp.json()

    async def upload_check_status(
        self, clip_id: str, operation_id: str
    ) -> dict[str, Any]:
        return (
            await self.get(
                f"/producer/upload-audio/{clip_id}/upload-check-status",
                operation_id=operation_id,
            )
            or {}
        )

    async def confirm_upload(self, clip_id: str, operation_id: str) -> dict[str, Any]:
        return (
            await self.post(
                f"/producer/upload-audio/{clip_id}/confirm",
                {"operation_id": operation_id},
            )
            or {}
        )

    async def remove_vocals(self, clip_id: str, operation_id: str) -> dict[str, Any]:
        return (
            await self.post(
                f"/producer/upload-audio/{clip_id}/remove-vocals",
                {"operation_id": operation_id},
            )
            or {}
        )
