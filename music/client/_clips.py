"""Flow Music 歌曲、封面与分轨 REST 接口。"""

import mimetypes
from pathlib import Path
from typing import Any

import httpx

from core import ConfigurationError, ReferenceNotFoundError

from ._base import MusicHttpBase


class ClipsMixin(MusicHttpBase):
    async def get_clips(self, clip_ids: list[str]) -> dict[str, dict[str, Any]]:
        if not clip_ids:
            return {}
        data = await self.post("/clips", {"clip_ids": list(clip_ids)}) or {}
        return data.get("clips", {})

    async def get_clip(self, clip_id: str) -> dict[str, Any]:
        clip = (await self.get_clips([clip_id])).get(clip_id)
        if not clip or clip.get("deleted_at") or not clip.get("created_at"):
            raise ReferenceNotFoundError(
                f"Flow Music clip {clip_id} not found.",
                route="flowmusic:clips",
            )
        return clip

    async def my_clips(
        self, limit: int = 20, offset: int = 0
    ) -> list[dict[str, Any]]:
        data = await self.get("/clips/auth-user", limit=limit, offset=offset) or {}
        return data.get("clips", [])

    async def delete_clips(self, clip_ids: list[str]) -> Any:
        return await self.post("/clips/delete", {"clip_ids": list(clip_ids)})

    async def update_clip(self, clip_id: str, **fields: Any) -> Any:
        return await self.request("PATCH", f"/clips/{clip_id}", json=fields)

    async def download_audio(
        self, clip_id: str, dest: Path, *, audio_format: str = "mp3"
    ) -> Path:
        """通过 /download/audio/{id} 流式下载指定格式音频并原子落盘。"""
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(f"{dest.suffix}.part")
        resp = await self.send(
            "GET",
            f"/download/audio/{clip_id}",
            params={"format": audio_format},
            timeout=httpx.Timeout(300.0, connect=20.0),
            stream=True,
        )
        try:
            with tmp.open("wb") as fh:
                async for chunk in resp.aiter_bytes(1 << 16):
                    fh.write(chunk)
            tmp.replace(dest)
            return dest
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        finally:
            await resp.aclose()

    async def upload_image(
        self, path: Path, *, image_type: str = "clip"
    ) -> dict[str, Any]:
        """上传封面图（不超过 5 MB）。"""
        content = path.read_bytes()
        if len(content) > 5 * 1024 * 1024:
            raise ConfigurationError("Cover image must be 5 MB or smaller.")
        mime = mimetypes.guess_type(path.name)[0] or "image/png"
        resp = await self.send(
            "POST",
            "/image/upload",
            files={"image": (path.name, content, mime)},
            data={"image_type": image_type},
            timeout=httpx.Timeout(120.0, connect=20.0),
        )
        return resp.json()

    async def generate_image(
        self, prompt: str, *, image_type: str = "clip"
    ) -> dict[str, Any]:
        """AI 生成封面图并返回含 image_id 的响应。"""
        return (
            await self.post(
                "/generate/image",
                {"prompt": prompt, "type": image_type},
                timeout=httpx.Timeout(120.0, connect=20.0),
            )
            or {}
        )

    async def stems(self, clip_id: str) -> dict[str, str]:
        resp = await self.send(
            "GET",
            f"/stems/clip/{clip_id}",
            timeout=httpx.Timeout(600.0, connect=20.0),
        )
        return (resp.json() or {}).get("stems", {})
