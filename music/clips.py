"""Flow Music 歌曲元数据、下载、详情更新与分轨落盘。"""

import asyncio
import base64
import json
import re
import time
import unicodedata
from pathlib import Path
from typing import Any

from core import ConfigurationError, FlowApiError

from .client import FlowMusicClient

VALID_PRIVACIES = ("private", "unlisted", "public")
_VALID_AUDIO_FORMATS = ("wav", "m4a", "mp3", "both")
_FORMATS = {"wav": "wav_url", "m4a": "audio_url"}


def clip_duration(clip: dict[str, Any]) -> float | None:
    raw = clip.get("duration")
    val = raw.get("value") if isinstance(raw, dict) else raw
    try:
        return float(val) if val is not None else None
    except TypeError, ValueError:
        return None


def _slugify(text: str | None, fallback: str = "untitled") -> str:
    ascii_text = (
        unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    )
    ascii_text = re.sub(r"[^\w\s-]", "", ascii_text).strip().lower()
    ascii_text = re.sub(r"[-\s]+", "-", ascii_text)
    return ascii_text[:60] or fallback


def clip_basename(clip: dict[str, Any]) -> str:
    return f"{_slugify(clip.get('title'))}_{str(clip['id'])[:8]}"


def _extract_source_clip_ids(op: dict[str, Any]) -> list[str]:
    ids: list[str] = []
    single = op.get("source_clip_id")
    if isinstance(single, str) and single.strip():
        ids.append(single.strip())
    multiple = op.get("source_clip_ids")
    if isinstance(multiple, list):
        for item in multiple:
            if isinstance(item, str) and item.strip() and item.strip() not in ids:
                ids.append(item.strip())
    graph = op.get("graph")
    if isinstance(graph, list):
        for node in graph:
            if (
                isinstance(node, dict)
                and node.get("node_type") == "Input"
                and isinstance(node.get("track_id"), str)
                and node["track_id"].strip()
                and node["track_id"].strip() not in ids
            ):
                ids.append(node["track_id"].strip())
    return ids


def clip_metadata(
    clip: dict[str, Any], *, source_clip_id_override: str | None = None
) -> dict[str, Any]:
    op = clip.get("operation") or {}
    lyrics = clip.get("lyrics") or {}
    source_ids = _extract_source_clip_ids(op)
    meta: dict[str, Any] = {
        "id": clip.get("id"),
        "title": clip.get("title"),
        "duration_s": clip_duration(clip),
        "sound_prompt": op.get("sound_prompt"),
        "lyrics": (lyrics.get("value") or {}).get("text")
        if isinstance(lyrics, dict)
        else None,
        "op_type": clip.get("op_type"),
        "conversation_id": op.get("conversation_id"),
        "source_clip_id": source_clip_id_override
        or (source_ids[0] if source_ids else None),
        "created_at": clip.get("created_at"),
        "privacy": clip.get("privacy"),
        "image_id": clip.get("image_id"),
        "wav_url": clip.get("wav_url"),
        "audio_url": clip.get("audio_url"),
        "image_url": clip.get("image_url"),
        "web_url": f"https://www.flowmusic.app/song/{clip.get('id')}",
    }
    if len(source_ids) > 1:
        meta["source_clip_ids"] = source_ids
    return meta


def clip_summary(clip: dict[str, Any]) -> dict[str, Any]:
    """返回精简歌曲摘要，供 list 列表使用以控制响应体积。"""
    op = clip.get("operation") or {}
    source_ids = _extract_source_clip_ids(op)
    return {
        "id": clip.get("id"),
        "title": clip.get("title"),
        "duration_s": clip_duration(clip),
        "op_type": clip.get("op_type"),
        "created_at": clip.get("created_at"),
        "conversation_id": op.get("conversation_id"),
        "source_clip_id": source_ids[0] if source_ids else None,
        "privacy": clip.get("privacy"),
        "web_url": f"https://www.flowmusic.app/song/{clip.get('id')}",
    }


async def _wait_for_cover(
    client: FlowMusicClient,
    clip: dict[str, Any],
    *,
    timeout: float = 30.0,
    interval: float = 2.0,
) -> dict[str, Any]:
    """短轮询等待歌曲封面 image_url 就绪。"""
    if clip.get("image_url") or timeout <= 0:
        return clip
    clip_id = str(clip["id"])
    deadline = time.monotonic() + timeout
    latest = clip
    while (remaining := deadline - time.monotonic()) > 0:
        await asyncio.sleep(min(interval, remaining))
        latest = await client.get_clip(clip_id)
        if latest.get("image_url"):
            return latest
    return latest


async def download_clip(
    client: FlowMusicClient,
    clip: dict[str, Any],
    out_dir: Path,
    *,
    audio_format: str = "mp3",
    download_cover: bool = False,
    wait_cover_s: float = 0.0,
    sidecar: bool = True,
    source_clip_id_override: str | None = None,
) -> dict[str, Any]:
    """下载歌曲音频（mp3 及分轨 wav 走代理接口；wav 缺失时回退 m4a）、可选封面及元数据 JSON。"""
    if audio_format not in _VALID_AUDIO_FORMATS:
        msg = (
            f"Unsupported audio format {audio_format!r}; "
            f"expected one of {', '.join(_VALID_AUDIO_FORMATS)}."
        )
        raise ConfigurationError(msg)
    is_stem = clip.get("op_type") == "audio__split_stems"
    # 封面就绪后再下载 mp3，服务端会一并内嵌封面帧
    if download_cover and not clip.get("image_url") and wait_cover_s > 0 and not is_stem:
        clip = await _wait_for_cover(client, clip, timeout=wait_cover_s)
    base = clip_basename(clip)
    formats = ("wav", "m4a") if audio_format == "both" else (audio_format,)
    files: list[str] = []
    warnings: list[str] = []
    for fmt in formats:
        # 分轨 clip 的 wav_url 直链返回 404，必须走 /download/audio/{id}?format=wav
        if fmt == "mp3" or (fmt == "wav" and is_stem):
            dest = out_dir / f"{base}.{fmt}"
            files.append(
                str(await client.download_audio(str(clip["id"]), dest, audio_format=fmt))
            )
            continue
        url = clip.get(_FORMATS[fmt])
        if not url and fmt == "wav" and clip.get("audio_url"):
            fmt, url = "m4a", clip["audio_url"]
        if not url:
            raise FlowApiError(
                f"Clip {clip.get('id')} has no {fmt} audio URL yet.",
                charged="yes",
                next_action="none",
            )
        dest = out_dir / f"{base}.{fmt}"
        files.append(str(await client.download_url_to(str(url), dest)))
    if download_cover:
        if clip.get("image_url"):
            files.append(
                str(
                    await client.download_url_to(
                        str(clip["image_url"]), out_dir / f"{base}.jpg"
                    )
                )
            )
        elif wait_cover_s > 0:
            warnings.append(
                f"Cover image for clip {clip.get('id')} was not ready within {int(wait_cover_s)}s; "
                "skipped .jpg download. Retry later with music_clips(action='download', download_cover=True)."
            )
        else:
            warnings.append(
                f"Clip {clip.get('id')} has no cover image_url yet; skipped .jpg download."
            )
    meta = clip_metadata(clip, source_clip_id_override=source_clip_id_override)
    if sidecar:
        out_dir.mkdir(parents=True, exist_ok=True)
        sidecar_path = out_dir / f"{base}.json"
        sidecar_path.write_text(
            json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        files.append(str(sidecar_path))
    result: dict[str, Any] = {"files": files, "metadata": meta}
    if warnings:
        result["warnings"] = warnings
    return result


async def update_clip_details(
    client: FlowMusicClient,
    clip_id: str,
    *,
    title: str | None = None,
    lyrics: str | None = None,
    clear_lyrics: bool = False,
    privacy: str | None = None,
    cover_image: Path | None = None,
    cover_prompt: str | None = None,
) -> dict[str, Any]:
    """更新歌曲标题、封面、展示歌词与隐私状态，返回最新元数据。"""
    clean_cover_prompt = cover_prompt.strip() if cover_prompt and cover_prompt.strip() else None
    if cover_image is not None and clean_cover_prompt is not None:
        raise ConfigurationError("Pass either cover_image or cover_prompt, not both.")
    if lyrics is not None and clear_lyrics:
        raise ConfigurationError("Pass either lyrics or clear_lyrics=True, not both.")
    if privacy is not None and privacy not in VALID_PRIVACIES:
        msg = f"Invalid privacy {privacy!r}; expected one of {', '.join(VALID_PRIVACIES)}."
        raise ConfigurationError(msg)

    image_id: str | None = None
    if cover_image is not None:
        res = await client.upload_image(cover_image, image_type="clip")
        image_id = res.get("image_id")
        if not image_id:
            raise FlowApiError(
                f"Cover image upload returned no image_id: {res}",
                charged="no",
                route="flowmusic:image/upload",
            )
    elif clean_cover_prompt is not None:
        res = await client.generate_image(clean_cover_prompt, image_type="clip")
        image_id = res.get("image_id")
        if not image_id:
            raise FlowApiError(
                f"Cover image generation returned no image_id: {res}",
                charged="maybe",
                route="flowmusic:generate/image",
            )

    meta_fields: dict[str, Any] = {}
    if title is not None and title.strip():
        meta_fields["title"] = title.strip()
    if image_id is not None:
        meta_fields["image_id"] = image_id
    if clear_lyrics:
        meta_fields["clear_user_edited_lyrics"] = True
    elif lyrics is not None:
        meta_fields["user_edited_lyrics"] = lyrics

    if not meta_fields and privacy is None:
        raise ConfigurationError("Provide at least one field to update.")

    # 网页端在同时修改封面/元数据与隐私时拆分为两次 PATCH
    if meta_fields:
        await client.update_clip(clip_id, **meta_fields)
    if privacy is not None:
        await client.update_clip(clip_id, privacy=privacy)

    return clip_metadata(await client.get_clip(clip_id))


def _sniff_ext(data: bytes) -> str:
    if data[4:8] == b"ftyp":
        return "m4a"
    if data[:4] == b"RIFF":
        return "wav"
    if data[:3] == b"ID3" or data[:2] in (b"\xff\xfb", b"\xff\xf3"):
        return "mp3"
    if data[:4] == b"fLaC":
        return "flac"
    return "bin"


def save_stems(
    clip: dict[str, Any], stems: dict[str, str], out_dir: Path
) -> list[str]:
    """将 base64 分轨音频嗅探格式后写入目标目录。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    base = clip_basename(clip)
    files: list[str] = []
    for name, b64 in stems.items():
        data = base64.b64decode(b64)
        target = out_dir / f"{base}_{_slugify(name)}.{_sniff_ext(data)}"
        target.write_bytes(data)
        files.append(str(target))
    return files


async def find_stem_clip_ids(
    client: FlowMusicClient, clip_id: str
) -> dict[str, str]:
    """从最近库内记录中查找分轨生成的四轨 clip ID 映射。"""
    recent = await client.my_clips(limit=20)
    for item in recent:
        if item.get("op_type") != "audio__split_stems":
            continue
        op = item.get("operation") or {}
        if op.get("source_clip_id") != clip_id:
            continue
        return {
            str(stem["stem_type"]): str(stem["clip_id"])
            for stem in (op.get("stems") or [])
            if isinstance(stem, dict) and stem.get("stem_type") and stem.get("clip_id")
        }
    return {}


async def download_stems(
    client: FlowMusicClient,
    clip: dict[str, Any],
    stems: dict[str, str],
    stem_clip_ids: dict[str, str],
    out_dir: Path,
    *,
    audio_format: str = "mp3",
) -> list[str]:
    """按指定格式保存分轨（m4a 直接解包 base64；mp3/wav 经代理接口下载）。"""
    if audio_format not in _VALID_AUDIO_FORMATS:
        msg = (
            f"Unsupported audio format {audio_format!r}; "
            f"expected one of {', '.join(_VALID_AUDIO_FORMATS)}."
        )
        raise ConfigurationError(msg)
    if audio_format == "m4a":
        return save_stems(clip, stems, out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    base = clip_basename(clip)
    formats = ("wav", "m4a") if audio_format == "both" else (audio_format,)
    files: list[str] = []
    for fmt in formats:
        if fmt == "m4a":
            files.extend(save_stems(clip, stems, out_dir))
            continue
        for name in stems:
            stem_cid = stem_clip_ids.get(name)
            if not stem_cid:
                raise FlowApiError(
                    f"Could not resolve stem clip_id for {name!r} to download {fmt}.",
                    charged="yes",
                    next_action="none",
                    route="flowmusic:stems",
                )
            dest = out_dir / f"{base}_{_slugify(name)}.{fmt}"
            files.append(
                str(await client.download_audio(stem_cid, dest, audio_format=fmt))
            )
    return files
