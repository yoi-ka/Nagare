"""Flow Music 素材库（Sound / Vocal / Stem / Lyrics）管理编排。"""

import asyncio
from pathlib import Path
from typing import Any

from core import ConfigurationError, FlowApiError

from .client import FlowMusicClient
from .uploads import upload_reference_audio

AUDIO_INGREDIENT_TYPES: dict[str, str] = {
    "sound": "Sound",
    "vocal": "Vocal",
    "stem": "Stem",
}
TEXT_INGREDIENT_TYPES: dict[str, str] = {
    "lyrics": "Lyrics",
}
INGREDIENT_TYPES: dict[str, str] = {
    **AUDIO_INGREDIENT_TYPES,
    **TEXT_INGREDIENT_TYPES,
}
_TYPE_TO_KIND: dict[str, str] = {
    asset_type.lower(): kind for kind, asset_type in INGREDIENT_TYPES.items()
}


def _require_kind(kind: str) -> tuple[str, str]:
    clean = kind.strip().lower()
    if clean not in INGREDIENT_TYPES:
        allowed = ", ".join(INGREDIENT_TYPES)
        msg = f"Unknown ingredient kind {kind!r}; expected one of {allowed}."
        raise ConfigurationError(msg)
    return clean, INGREDIENT_TYPES[clean]


def ingredient_metadata(
    item: dict[str, Any], *, kind: str | None = None
) -> dict[str, Any]:
    """将后端素材项规范化为统一字典，音频素材显式暴露 clip_id 供生曲复用。"""
    resolved_kind = kind or _TYPE_TO_KIND.get(str(item.get("asset_type") or "").lower())
    nested_clip = item.get("clip") or item.get("audio_clip") or {}
    if not isinstance(nested_clip, dict):
        nested_clip = {}

    raw: dict[str, Any] = {
        "id": item.get("id"),
        "kind": resolved_kind,
        "asset_type": item.get("asset_type"),
        "title": item.get("title"),
        "created_at": item.get("created_at"),
        "updated_at": item.get("updated_at"),
    }
    if resolved_kind == "lyrics":
        raw["lyrics"] = item.get("text")
        raw["source_clip_id"] = item.get("source_clip_id")
    else:
        raw["clip_id"] = (
            item.get("audio_clip_id")
            or item.get("clip_id")
            or nested_clip.get("id")
        )
        raw["duration_s"] = item.get("duration_s") or item.get("duration")
        raw["audio_url"] = item.get("audio_url") or nested_clip.get("audio_url")
        raw["stem_type"] = item.get("stem_type")
    return {k: v for k, v in raw.items() if v is not None}


async def list_ingredients(
    client: FlowMusicClient, *, kind: str | None = None
) -> list[dict[str, Any]]:
    """列出指定类型或全部四种类型的素材。"""
    if kind is not None:
        clean, asset_type = _require_kind(kind)
        if clean == "lyrics":
            items = await client.list_text_ingredients(asset_type)
        else:
            items = await client.list_audio_ingredients(asset_type)
        return [ingredient_metadata(item, kind=clean) for item in items]

    kinds = ("sound", "vocal", "stem", "lyrics")
    results = await asyncio.gather(
        client.list_audio_ingredients("Sound"),
        client.list_audio_ingredients("Vocal"),
        client.list_audio_ingredients("Stem"),
        client.list_text_ingredients("Lyrics"),
    )
    out: list[dict[str, Any]] = []
    for k, items in zip(kinds, results, strict=True):
        out.extend(ingredient_metadata(item, kind=k) for item in items)
    return out


async def save_ingredient(
    client: FlowMusicClient,
    kind: str,
    *,
    clip_id: str | None = None,
    audio_path: Path | None = None,
    remove_vocals: bool = False,
    title: str | None = None,
    lyrics: str | None = None,
) -> dict[str, Any]:
    """保存音频素材（已有 clip_id 或本地文件上传）或歌词素材。"""
    clean, asset_type = _require_kind(kind)
    clean_title = title.strip() if title and title.strip() else None

    if clean == "lyrics":
        if not clean_title or not lyrics or not lyrics.strip():
            raise ConfigurationError(
                "Saving a lyrics ingredient requires non-blank title and lyrics."
            )
        if audio_path is not None:
            raise ConfigurationError(
                "audio_path is not supported for lyrics ingredients."
            )
        created = await client.create_text_ingredient(
            clean_title, lyrics, source_clip_id=clip_id
        )
        return ingredient_metadata(created, kind="lyrics")

    if bool(clip_id) == (audio_path is not None):
        raise ConfigurationError(
            "Saving an audio ingredient requires exactly one of clip_id or audio_path."
        )
    if lyrics is not None:
        raise ConfigurationError("lyrics is only supported for kind='lyrics'.")

    if audio_path is not None:
        uploaded = await upload_reference_audio(
            client, audio_path, remove_vocals=remove_vocals
        )
        resolved_clip_id = str(uploaded["id"])
    else:
        assert clip_id is not None
        await client.get_clip(clip_id)
        resolved_clip_id = clip_id

    created = await client.create_audio_ingredient(resolved_clip_id, asset_type)
    if clean_title:
        ing_id = created.get("id")
        if not ing_id:
            raise FlowApiError(
                f"Audio ingredient creation returned no id: {created}",
                charged="no",
                route="flowmusic:mono/library/audio",
            )
        updated = await client.update_audio_ingredient(str(ing_id), clean_title)
        if isinstance(updated, dict) and updated:
            created = {**created, **updated}
        else:
            created = {**created, "title": clean_title}
    return ingredient_metadata(created, kind=clean)


async def update_ingredient(
    client: FlowMusicClient,
    kind: str,
    ingredient_id: str,
    *,
    title: str | None = None,
    lyrics: str | None = None,
) -> dict[str, Any]:
    """更新素材标题（音频）或标题/歌词正文（歌词）。"""
    clean, _ = _require_kind(kind)
    clean_title = title.strip() if title and title.strip() else None

    if clean == "lyrics":
        if clean_title is None and lyrics is None:
            raise ConfigurationError(
                "Updating a lyrics ingredient requires title and/or lyrics."
            )
        res = await client.update_text_ingredient(
            ingredient_id, title=clean_title, text=lyrics
        )
        if isinstance(res, dict) and res:
            return ingredient_metadata(res, kind="lyrics")
        out: dict[str, Any] = {"id": ingredient_id, "kind": "lyrics"}
        if clean_title is not None:
            out["title"] = clean_title
        if lyrics is not None:
            out["lyrics"] = lyrics
        return out

    if lyrics is not None:
        raise ConfigurationError("lyrics is only supported for kind='lyrics'.")
    if not clean_title:
        raise ConfigurationError(
            "Updating an audio ingredient requires a non-blank title."
        )
    res = await client.update_audio_ingredient(ingredient_id, clean_title)
    if isinstance(res, dict) and res:
        return ingredient_metadata(res, kind=clean)
    return {"id": ingredient_id, "kind": clean, "title": clean_title}


async def trim_ingredient(
    client: FlowMusicClient,
    ingredient_id: str,
    start_s: float,
    end_s: float,
    *,
    kind: str | None = None,
) -> dict[str, Any]:
    """裁剪音频素材的起止时间区间。"""
    clean: str | None = None
    if kind is not None:
        clean, _ = _require_kind(kind)
        if clean == "lyrics":
            raise ConfigurationError(
                "trim is only supported for audio ingredients (sound, vocal, stem)."
            )
    if start_s < 0 or end_s <= start_s:
        raise ConfigurationError(
            f"Invalid trim range {start_s}-{end_s}: start must be >= 0 and before end."
        )
    res = await client.trim_audio_ingredient(ingredient_id, start_s, end_s)
    if isinstance(res, dict) and res:
        return ingredient_metadata(res, kind=clean)
    return {"id": ingredient_id, "start_s": float(start_s), "end_s": float(end_s)}


async def delete_ingredient(
    client: FlowMusicClient, kind: str, ingredient_id: str
) -> None:
    """删除指定音频或歌词素材。"""
    clean, _ = _require_kind(kind)
    if clean == "lyrics":
        await client.delete_text_ingredient(ingredient_id)
    else:
        await client.delete_audio_ingredient(ingredient_id)
