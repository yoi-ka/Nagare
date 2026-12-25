"""Flow Music 模板短视频与 AI Music Video REST 接口。"""

from typing import Any

import httpx

from core import FlowApiError

from ._base import MusicHttpBase


class VideoMixin(MusicHttpBase):
    async def create_clip_video(self, clip_id: str, preset: str) -> dict[str, Any]:
        return (
            await self.post(
                "/video/clip",
                {"clip_id": clip_id, "preset": preset},
                timeout=httpx.Timeout(120.0, connect=20.0),
            )
            or {}
        )

    async def clip_video_status(self, job_id: str) -> dict[str, Any]:
        return await self.get(f"/video/clip/{job_id}/status") or {}

    async def social_video_quota(self) -> dict[str, Any]:
        return await self.get("/music-video/social-quota") or {}

    async def list_music_videos(self) -> list[dict[str, Any]]:
        data = await self.get("/music-videos/get")
        if data is None:
            return []
        if isinstance(data, list):
            return data
        if isinstance(data, dict) and isinstance(data.get("data"), list):
            return data["data"]
        raise FlowApiError(
            f"Unexpected music videos response: {data}",
            charged="no",
            route="flowmusic:music-videos/get",
        )

    async def get_music_video(self, video_id: str) -> dict[str, Any]:
        data = await self.get(f"/music-video/get/{video_id}") or {}
        if isinstance(data, dict) and isinstance(data.get("data"), dict):
            return data["data"]
        return data if isinstance(data, dict) else {}

    async def music_video_status(self, video_id: str) -> dict[str, Any]:
        return await self.get(f"/music-video/{video_id}/status") or {}

    async def delete_music_video(self, video_id: str) -> Any:
        return await self.request("DELETE", f"/music-video/{video_id}")
