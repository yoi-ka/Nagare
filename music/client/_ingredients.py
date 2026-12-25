"""Flow Music 素材库（Ingredients）REST 接口。"""

from typing import Any

from core import FlowApiError

from ._base import MusicHttpBase


class IngredientsMixin(MusicHttpBase):
    async def list_audio_ingredients(self, asset_type: str) -> list[dict[str, Any]]:
        data = await self.get("/mono/library/audio", asset_type=asset_type)
        if data is None:
            return []
        if isinstance(data, list):
            return data
        raise FlowApiError(
            f"Unexpected audio ingredients response: {data}",
            charged="no",
            route="flowmusic:mono/library/audio",
        )

    async def create_audio_ingredient(
        self, audio_clip_id: str, asset_type: str
    ) -> dict[str, Any]:
        return (
            await self.post(
                "/mono/library/audio",
                {"audio_clip_id": audio_clip_id, "asset_type": asset_type},
            )
            or {}
        )

    async def update_audio_ingredient(
        self, ingredient_id: str, title: str
    ) -> dict[str, Any]:
        return (
            await self.request(
                "PATCH",
                f"/mono/library/audio/{ingredient_id}",
                json={"title": title},
            )
            or {}
        )

    async def trim_audio_ingredient(
        self, ingredient_id: str, start_s: float, end_s: float
    ) -> dict[str, Any]:
        return (
            await self.post(
                f"/mono/library/audio/{ingredient_id}/trim",
                {"start_s": float(start_s), "end_s": float(end_s)},
            )
            or {}
        )

    async def delete_audio_ingredient(self, ingredient_id: str) -> Any:
        return await self.request("DELETE", f"/mono/library/audio/{ingredient_id}")

    async def list_text_ingredients(
        self, asset_type: str = "Lyrics"
    ) -> list[dict[str, Any]]:
        data = await self.get("/mono/library/text", asset_type=asset_type)
        if data is None:
            return []
        if isinstance(data, list):
            return data
        raise FlowApiError(
            f"Unexpected text ingredients response: {data}",
            charged="no",
            route="flowmusic:mono/library/text",
        )

    async def create_text_ingredient(
        self,
        title: str,
        text: str,
        *,
        source_clip_id: str | None = None,
        asset_type: str = "Lyrics",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "title": title,
            "text": text,
            "asset_type": asset_type,
        }
        if source_clip_id:
            body["source_clip_id"] = source_clip_id
        return await self.post("/mono/library/text", body) or {}

    async def update_text_ingredient(
        self,
        ingredient_id: str,
        *,
        title: str | None = None,
        text: str | None = None,
    ) -> dict[str, Any]:
        body = {k: v for k, v in (("title", title), ("text", text)) if v is not None}
        return (
            await self.request(
                "PATCH",
                f"/mono/library/text/{ingredient_id}",
                json=body,
            )
            or {}
        )

    async def delete_text_ingredient(self, ingredient_id: str) -> Any:
        return await self.request("DELETE", f"/mono/library/text/{ingredient_id}")
