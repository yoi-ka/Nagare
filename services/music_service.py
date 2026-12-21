"""Flow Music 业务服务层（纯 HTTP，不占用 Flow 浏览器锁）。"""

from pathlib import Path
from typing import Any

import auth
from core import get_logger, get_settings, music_output_dir
from music import (
    DEFAULT_MUSIC_MODEL,
    FlowMusicClient,
    GenerationResult,
    MusicSessionStore,
    clip_metadata,
    download_clip,
    edit_song,
    generate_chat,
    generate_direct,
    parse_section,
    save_stems,
    upload_reference_audio,
)

from .tasks import task_manager

log = get_logger(__name__)


def _resolve(profile: str | None) -> tuple[str, Path, str | None]:
    target = None if profile in (None, "default") else profile
    resolved = auth.resolve_profile(target)
    settings = get_settings()
    return resolved, auth.profile_dir(resolved), settings.proxy_for(resolved)


def _target_out_dir(out_dir: Path | None) -> Path:
    return out_dir if out_dir is not None else music_output_dir(get_settings().output_dir)


async def _finish_generation(
    client: FlowMusicClient,
    res: GenerationResult,
    *,
    download: bool,
    audio_format: str,
    cover: bool,
    out_dir: Path | None,
) -> dict[str, Any]:
    dest = _target_out_dir(out_dir)
    clips: list[dict[str, Any]] = []
    for clip in res.clips:
        if download:
            info = await download_clip(
                client,
                clip,
                dest,
                audio_format=audio_format,
                cover=cover,
            )
            clips.append({**info["metadata"], "files": info["files"]})
        else:
            clips.append(clip_metadata(clip))
    return {
        "status": "ok",
        "conversation_id": res.conversation_id,
        "title": res.title,
        "producer_message": res.message,
        "suggestions": res.suggestions,
        "clips": clips,
    }


async def music_auth_status(*, profile: str) -> dict[str, Any]:
    """探测 Flow Music 登录态，未登录或异常时不抛错以免影响 Flow 状态。"""
    _, pdir, proxy = _resolve(profile)
    store = MusicSessionStore(pdir)
    if not store.exists():
        return {"authenticated": False, "status": "not_logged_in"}
    try:
        async with FlowMusicClient(pdir, proxy=proxy) as client:
            await client.tokens.access_token()
            sub = await client.subscription()
            return {
                "authenticated": True,
                "status": "authenticated",
                "email": client.tokens.session.email,
                "subscription": sub.get("data"),
            }
    except Exception as exc:  # noqa: BLE001
        return {
            "authenticated": False,
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
        }


async def music_credits_optional(*, profile: str) -> dict[str, Any] | None:
    """已登录 Flow Music 时返回积分信息，未登录返回 None。"""
    _, pdir, proxy = _resolve(profile)
    if not MusicSessionStore(pdir).exists():
        return None
    try:
        async with FlowMusicClient(pdir, proxy=proxy) as client:
            data = await client.credits()
            return data.get("data") if isinstance(data, dict) else {"raw": data}
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}


async def music_models_optional(*, profile: str) -> list[dict[str, Any]] | None:
    """已登录 Flow Music 时返回可用模型列表，未登录返回 None。"""
    _, pdir, proxy = _resolve(profile)
    if not MusicSessionStore(pdir).exists():
        return None
    try:
        async with FlowMusicClient(pdir, proxy=proxy) as client:
            return await client.models()
    except Exception as exc:  # noqa: BLE001
        log.warning("music.models_fetch_failed", profile=profile, error=type(exc).__name__)
        return None


async def generate_music(
    *,
    prompt: str,
    model: str | None = None,
    lyrics: str | None = None,
    instrumental: bool = False,
    reference_audio: str | None = None,
    remove_vocals: bool = False,
    direct: bool = False,
    count: int = 1,
    title: str | None = None,
    conversation_id: str | None = None,
    download: bool = True,
    audio_format: str = "wav",
    cover: bool = False,
    out_dir: Path | None = None,
    profile: str | None = None,
    wait: bool = True,
) -> dict[str, Any]:
    """生成音乐或续聊改歌（支持 AI 制作人模式与 direct 直出模式）。"""
    resolved, pdir, proxy = _resolve(profile)
    selected_model = model or DEFAULT_MUSIC_MODEL

    async def _run(_record: Any, _on_cp: Any) -> dict[str, Any]:
        async with FlowMusicClient(pdir, proxy=proxy) as client:
            if direct:
                res = await generate_direct(
                    client,
                    prompt,
                    count=count,
                    title=title,
                    lyrics=lyrics,
                    instrumental=instrumental,
                    conversation_id=conversation_id,
                    model=selected_model,
                )
            else:
                attachments: list[dict[str, Any]] = []
                if reference_audio:
                    uploaded = await upload_reference_audio(
                        client,
                        Path(reference_audio),
                        remove_vocals=remove_vocals,
                    )
                    attachments.append(uploaded)
                res = await generate_chat(
                    client,
                    prompt,
                    conversation_id=conversation_id,
                    model=selected_model,
                    lyrics=lyrics,
                    instrumental=instrumental,
                    attachments=attachments or None,
                )
            return await _finish_generation(
                client,
                res,
                download=download,
                audio_format=audio_format,
                cover=cover,
                out_dir=out_dir,
            )

    return await task_manager.submit(
        profile=resolved,
        task_type="music_generate",
        runner=_run,
        wait=wait,
    )


async def edit_music(
    *,
    action: str,
    clip_id: str,
    instruction: str | None = None,
    strength: float | None = None,
    extend_seconds: float | None = None,
    extend_from: float | None = None,
    sections: list[str] | None = None,
    title: str | None = None,
    count: int = 1,
    conversation_id: str | None = None,
    model: str | None = None,
    download: bool = True,
    audio_format: str = "wav",
    cover: bool = False,
    out_dir: Path | None = None,
    profile: str | None = None,
    wait: bool = True,
) -> dict[str, Any]:
    """使用 Lyria 4 执行 cover / extend / replace 编辑。"""
    resolved, pdir, proxy = _resolve(profile)
    selected_model = model or DEFAULT_MUSIC_MODEL
    parsed_sections = [parse_section(s) for s in sections] if sections else None

    async def _run(_record: Any, _on_cp: Any) -> dict[str, Any]:
        async with FlowMusicClient(pdir, proxy=proxy) as client:
            clip = await client.get_clip(clip_id)
            res = await edit_song(
                client,
                clip,
                action,
                instruction=instruction,
                strength=strength,
                extend_s=extend_seconds,
                extend_from_s=extend_from,
                sections=parsed_sections,
                title=title,
                count=count,
                conversation_id=conversation_id,
                model=selected_model,
            )
            return await _finish_generation(
                client,
                res,
                download=download,
                audio_format=audio_format,
                cover=cover,
                out_dir=out_dir,
            )

    return await task_manager.submit(
        profile=resolved,
        task_type="music_edit",
        runner=_run,
        wait=wait,
    )


async def split_stems(
    *,
    clip_id: str,
    out_dir: Path | None = None,
    profile: str | None = None,
    wait: bool = True,
) -> dict[str, Any]:
    """将指定歌曲分离为四轨（vocals / drums / bass / other）并落盘。"""
    resolved, pdir, proxy = _resolve(profile)
    dest = _target_out_dir(out_dir)

    async def _run(_record: Any, _on_cp: Any) -> dict[str, Any]:
        async with FlowMusicClient(pdir, proxy=proxy) as client:
            clip = await client.get_clip(clip_id)
            stems = await client.stems(clip_id)
            files = save_stems(clip, stems, dest)
            return {
                "status": "ok",
                "clip_id": clip_id,
                "stems": list(stems.keys()),
                "files": files,
            }

    return await task_manager.submit(
        profile=resolved,
        task_type="music_stems",
        runner=_run,
        wait=wait,
    )


async def manage_clips(
    *,
    action: str,
    clip_id: str | None = None,
    title: str | None = None,
    limit: int = 20,
    offset: int = 0,
    audio_format: str = "wav",
    cover: bool = False,
    out_dir: Path | None = None,
    profile: str | None = None,
) -> dict[str, Any]:
    """统一管理 Flow Music 歌曲：list / get / download / rename / delete。"""
    resolved, pdir, proxy = _resolve(profile)
    async with FlowMusicClient(pdir, proxy=proxy) as client:
        if action == "list":
            items = await client.my_clips(limit=limit, offset=offset)
            return {
                "status": "ok",
                "action": "list",
                "clips": [clip_metadata(c) for c in items],
                "count": len(items),
            }
        assert clip_id is not None
        if action == "get":
            clip = await client.get_clip(clip_id)
            return {"status": "ok", "action": "get", "clip": clip_metadata(clip)}
        if action == "download":
            clip = await client.get_clip(clip_id)
            info = await download_clip(
                client,
                clip,
                _target_out_dir(out_dir),
                audio_format=audio_format,
                cover=cover,
            )
            return {
                "status": "ok",
                "action": "download",
                "clip": info["metadata"],
                "files": info["files"],
            }
        if action == "rename":
            assert title is not None
            await client.update_clip(clip_id, title=title)
            return {
                "status": "ok",
                "action": "rename",
                "clip_id": clip_id,
                "title": title,
            }
        if action == "delete":
            await client.delete_clips([clip_id])
            return {
                "status": "ok",
                "action": "delete",
                "clip_id": clip_id,
                "deleted": True,
            }
    msg = f"Unsupported music clip action: {action!r}"
    raise ValueError(msg)
