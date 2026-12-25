"""Flow Music 业务服务层（纯 HTTP，不占用 Flow 浏览器锁）。"""

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import auth
from core import (
    ConfigurationError,
    FlowApiError,
    get_logger,
    get_settings,
    music_output_dir,
)
from music import (
    DEFAULT_MUSIC_MODEL,
    FlowMusicClient,
    GenerationResult,
    clip_metadata,
    clip_summary,
    create_social_video,
    create_template_video,
    delete_ingredient,
    download_clip,
    download_stems,
    edit_song,
    find_stem_clip_ids,
    generate_chat,
    generate_direct,
    list_ingredients,
    music_video_metadata,
    parse_section,
    parse_time,
    save_ingredient,
    trim_ingredient,
    trim_song,
    update_clip_details,
    update_ingredient,
    upload_reference_audio,
    upload_reference_image,
)

from .credits import record_spend
from .tasks import task_manager

log = get_logger(__name__)


def _resolve(profile: str | None) -> tuple[str, Path, str | None]:
    target = None if profile in (None, "default") else profile
    resolved = auth.resolve_profile(target)
    settings = get_settings()
    return resolved, auth.profile_dir(resolved), settings.proxy_for(resolved)


async def _read_music_credit_balance(client: FlowMusicClient) -> int | None:
    """读取 Flow Music 积分余额，失败时记录 warning 并返回 None。"""
    try:
        data = await client.credits()
        payload = data.get("data") if isinstance(data, dict) else None
        if isinstance(payload, dict) and "credits_remaining" in payload:
            val = payload["credits_remaining"]
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return int(val) if isinstance(val, float) and val.is_integer() else round(val)
    except Exception as exc:  # noqa: BLE001
        log.warning("music.credits_read_failed", error=type(exc).__name__)
    return None


async def _read_music_credits_after(
    client: FlowMusicClient,
    credits_before: int | None,
    *,
    expect_charge: bool,
    polls: int = 4,
    interval: float = 1.5,
) -> tuple[int | None, bool]:
    """读取扣费后余额，预期扣费但未变动时短轮询吸收异步延迟。"""
    credits_after = await _read_music_credit_balance(client)
    if (
        not expect_charge
        or credits_before is None
        or credits_after is None
        or credits_after < credits_before
    ):
        return credits_after, False
    for _ in range(polls):
        await asyncio.sleep(interval)
        credits_after = await _read_music_credit_balance(client)
        if credits_after is None or credits_after < credits_before:
            return credits_after, False
    return credits_after, True


_DELAYED_CREDITS_WARNING = (
    "Flow Music credit deduction may be delayed upstream; "
    "check get_credits later for the settled balance."
)


async def _submit(
    profile: str | None,
    task_type: str,
    fn: Callable[[FlowMusicClient, str], Awaitable[dict[str, Any]]],
    *,
    wait: bool,
) -> dict[str, Any]:
    resolved, pdir, proxy = _resolve(profile)

    async def _run(_record: Any, _on_cp: Any) -> dict[str, Any]:
        async with FlowMusicClient(pdir, proxy=proxy) as client:
            return await fn(client, resolved)

    return await task_manager.submit(
        profile=resolved,
        task_type=task_type,
        runner=_run,
        wait=wait,
    )


async def _resolve_ref_clips(
    client: FlowMusicClient,
    items: list[str],
    *,
    remove_vocals: bool,
) -> tuple[list[dict[str, Any]], list[str]]:
    clips: list[dict[str, Any]] = []
    uploaded_clip_ids: list[str] = []
    for item in items:
        clean = item.strip()
        try:
            uuid.UUID(clean)
            is_clip_id = True
        except ValueError:
            is_clip_id = False
        if is_clip_id:
            clips.append(await client.get_clip(clean))
        else:
            uploaded = await upload_reference_audio(
                client, Path(clean), remove_vocals=remove_vocals
            )
            clips.append(uploaded)
            if uploaded.get("id"):
                uploaded_clip_ids.append(str(uploaded["id"]))
    return clips, uploaded_clip_ids


async def _upload_direct_cover(client: FlowMusicClient, path: str) -> str:
    res = await client.upload_image(Path(path), image_type="clip")
    image_id = res.get("image_id")
    if not image_id:
        raise FlowApiError(
            f"Cover image upload returned no image_id: {res}",
            charged="no",
            route="flowmusic:image/upload",
        )
    return str(image_id)


async def _finish_generation(
    client: FlowMusicClient,
    res: GenerationResult,
    *,
    download: bool,
    audio_format: str,
    download_cover: bool,
    out_dir: Path | None,
    uploaded_clip_ids: list[str] | None = None,
    spend: dict[str, int | None] | None = None,
) -> dict[str, Any]:
    dest = out_dir or music_output_dir(get_settings().output_dir)
    clips: list[dict[str, Any]] = []
    warnings: list[str] = []
    for clip in res.clips:
        if download:
            info = await download_clip(
                client,
                clip,
                dest,
                audio_format=audio_format,
                download_cover=download_cover,
                wait_cover_s=30.0,
                source_clip_id_override=res.source_clip_id,
            )
            clips.append({**info["metadata"], "files": info["files"]})
            warnings.extend(info.get("warnings") or ())
        else:
            clips.append(
                clip_metadata(clip, source_clip_id_override=res.source_clip_id)
            )
    payload: dict[str, Any] = {
        "status": "ok",
        "model": res.model,
        "conversation_id": res.conversation_id,
        "title": res.title or (clips[0].get("title") if clips else None),
        "producer_message": res.message,
        "suggestions": res.suggestions,
        "clips": clips,
    }
    if uploaded_clip_ids:
        payload["uploaded_clip_ids"] = uploaded_clip_ids
    if warnings:
        payload["warnings"] = warnings
    if spend:
        payload.update(spend)
    return payload


async def music_auth_status(*, profile: str) -> dict[str, Any]:
    """探测 Flow Music 登录态，未登录或异常时不抛错以免影响 Flow 状态。"""
    _, pdir, proxy = _resolve(profile)
    if not auth.MusicSessionStore(pdir).exists():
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
    """已登录 Flow Music 时返回积分余额（仅保留 credits_remaining），未登录返回 None。"""
    _, pdir, proxy = _resolve(profile)
    if not auth.MusicSessionStore(pdir).exists():
        return None
    try:
        async with FlowMusicClient(pdir, proxy=proxy) as client:
            data = await client.credits()
            payload = data.get("data") if isinstance(data, dict) else {"raw": data}
            if isinstance(payload, dict) and "credits_remaining" in payload:
                val = payload["credits_remaining"]
                credits = (
                    int(val) if isinstance(val, float) and val.is_integer() else val
                )
                return {"credits_remaining": credits}
            return payload
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}


async def music_models_optional(*, profile: str) -> list[dict[str, Any]] | None:
    """已登录 Flow Music 时返回可用模型列表，未登录返回 None。"""
    _, pdir, proxy = _resolve(profile)
    if not auth.MusicSessionStore(pdir).exists():
        return None
    try:
        async with FlowMusicClient(pdir, proxy=proxy) as client:
            return await client.models()
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "music.models_fetch_failed", profile=profile, error=type(exc).__name__
        )
        return None


async def generate_music(
    *,
    prompt: str,
    model: str | None = None,
    lyrics: str | None = None,
    instrumental: bool = False,
    bpm: int | None = None,
    duration: str | None = None,
    seed: int | None = None,
    reference_audio: str | list[str] | None = None,
    reference_image: str | None = None,
    remove_vocals: bool = False,
    direct: bool = False,
    count: int = 1,
    title: str | None = None,
    conversation_id: str | None = None,
    download: bool = True,
    audio_format: str = "mp3",
    download_cover: bool = False,
    out_dir: Path | None = None,
    profile: str | None = None,
    wait: bool = True,
) -> dict[str, Any]:
    """生成音乐或续聊改歌（支持 Style 参数、多参考音频与参考图）。"""
    selected_model = model or DEFAULT_MUSIC_MODEL
    duration_s = parse_time(duration) if duration is not None else None
    ref_items = (
        [reference_audio]
        if isinstance(reference_audio, str)
        else list(reference_audio or [])
    )
    if remove_vocals:
        has_local_audio = False
        for item in ref_items:
            try:
                uuid.UUID(item.strip())
            except ValueError:
                has_local_audio = True
                break
        if not has_local_audio:
            raise ConfigurationError(
                "remove_vocals=True requires at least one local file path in reference_audio."
            )

    async def _run(client: FlowMusicClient, resolved: str) -> dict[str, Any]:
        credits_before = await _read_music_credit_balance(client)
        ref_clips, uploaded_clip_ids = await _resolve_ref_clips(
            client, ref_items, remove_vocals=remove_vocals
        )
        if direct:
            image_id = (
                await _upload_direct_cover(client, reference_image)
                if reference_image
                else None
            )
            res = await generate_direct(
                client,
                prompt,
                count=count,
                title=title,
                lyrics=lyrics,
                instrumental=instrumental,
                bpm=bpm,
                duration_s=duration_s,
                seed=seed,
                reference_clip_ids=[str(c["id"]) for c in ref_clips] or None,
                image_id=image_id,
                conversation_id=conversation_id,
                model=selected_model,
            )
        else:
            image_attachments = (
                [await upload_reference_image(client, Path(reference_image))]
                if reference_image
                else None
            )
            res = await generate_chat(
                client,
                prompt,
                conversation_id=conversation_id,
                model=selected_model,
                title=title,
                lyrics=lyrics,
                instrumental=instrumental,
                bpm=bpm,
                duration_s=duration_s,
                seed=seed,
                attachments=ref_clips or None,
                image_attachments=image_attachments,
            )
        payload = await _finish_generation(
            client,
            res,
            download=download,
            audio_format=audio_format,
            download_cover=download_cover,
            out_dir=out_dir,
            uploaded_clip_ids=uploaded_clip_ids,
        )
        # 下载完成后再读取余额，留出上游异步结算窗口
        credits_after, credits_pending = await _read_music_credits_after(
            client, credits_before, expect_charge=True
        )
        first_clip_id = str(res.clips[0]["id"]) if res.clips else None
        spend = record_spend(
            profile=resolved,
            operation="music_generate",
            credits_before=credits_before,
            credits_after=credits_after,
            model=selected_model,
            media_id=first_clip_id,
            prompt=prompt,
            credit_pool="music",
        )
        payload.update(spend)
        if credits_pending:
            payload.setdefault("warnings", []).append(_DELAYED_CREDITS_WARNING)
        return payload

    return await _submit(profile, "music_generate", _run, wait=wait)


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
    audio_format: str = "mp3",
    download_cover: bool = False,
    out_dir: Path | None = None,
    profile: str | None = None,
    wait: bool = True,
) -> dict[str, Any]:
    """执行 cover / extend / replace / trim 歌曲编辑。"""
    selected_model = model or DEFAULT_MUSIC_MODEL
    parsed_sections = [parse_section(s) for s in sections] if sections else None

    async def _run(client: FlowMusicClient, resolved: str) -> dict[str, Any]:
        credits_before = await _read_music_credit_balance(client)
        clip = await client.get_clip(clip_id)
        if action == "trim":
            if not parsed_sections or len(parsed_sections) != 1:
                raise ConfigurationError(
                    "action='trim' requires exactly one section (e.g. ['0:10-0:45'])."
                )
            start_s, end_s = parsed_sections[0]
            res = await trim_song(
                client,
                clip,
                start_s,
                end_s,
                title=title,
                conversation_id=conversation_id,
                model=selected_model,
            )
        else:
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
        payload = await _finish_generation(
            client,
            res,
            download=download,
            audio_format=audio_format,
            download_cover=download_cover,
            out_dir=out_dir,
        )
        credits_after, credits_pending = await _read_music_credits_after(
            client, credits_before, expect_charge=(action != "trim")
        )
        first_clip_id = str(res.clips[0]["id"]) if res.clips else None
        spend = record_spend(
            profile=resolved,
            operation="music_edit",
            credits_before=credits_before,
            credits_after=credits_after,
            model=selected_model,
            media_id=first_clip_id,
            prompt=instruction or action,
            credit_pool="music",
        )
        payload.update(spend)
        if credits_pending:
            payload.setdefault("warnings", []).append(_DELAYED_CREDITS_WARNING)
        return payload

    return await _submit(profile, "music_edit", _run, wait=wait)


async def split_stems(
    *,
    clip_id: str,
    audio_format: str = "mp3",
    out_dir: Path | None = None,
    profile: str | None = None,
    wait: bool = True,
) -> dict[str, Any]:
    """将指定歌曲分离为四轨（vocals / drums / bass / other）并落盘。"""
    dest = out_dir or music_output_dir(get_settings().output_dir)

    async def _run(client: FlowMusicClient, resolved: str) -> dict[str, Any]:
        credits_before = await _read_music_credit_balance(client)
        clip = await client.get_clip(clip_id)
        stems = await client.stems(clip_id)
        stem_clip_ids = await find_stem_clip_ids(client, clip_id)
        files = await download_stems(
            client,
            clip,
            stems,
            stem_clip_ids,
            dest,
            audio_format=audio_format,
        )
        credits_after, credits_pending = await _read_music_credits_after(
            client, credits_before, expect_charge=True
        )
        spend = record_spend(
            profile=resolved,
            operation="music_stems",
            credits_before=credits_before,
            credits_after=credits_after,
            media_id=clip_id,
            credit_pool="music",
        )
        payload: dict[str, Any] = {
            "status": "ok",
            "clip_id": clip_id,
            "audio_format": audio_format,
            "stems": list(stems.keys()),
            "stem_clip_ids": stem_clip_ids,
            "files": files,
            **spend,
        }
        if credits_pending:
            payload["warnings"] = [_DELAYED_CREDITS_WARNING]
        return payload

    return await _submit(profile, "music_stems", _run, wait=wait)


async def manage_clips(
    *,
    action: str,
    clip_id: str | None = None,
    title: str | None = None,
    lyrics: str | None = None,
    clear_lyrics: bool = False,
    privacy: str | None = None,
    cover_image: str | None = None,
    cover_prompt: str | None = None,
    limit: int = 20,
    offset: int = 0,
    audio_format: str = "mp3",
    download_cover: bool = False,
    out_dir: Path | None = None,
    profile: str | None = None,
) -> dict[str, Any]:
    """统一管理 Flow Music 歌曲：list / get / download / rename / update / delete。"""
    _, pdir, proxy = _resolve(profile)
    async with FlowMusicClient(pdir, proxy=proxy) as client:
        match action:
            case "list":
                if limit < 100:
                    raw_items = await client.my_clips(limit=limit + 1, offset=offset)
                    has_more = len(raw_items) > limit
                    items = raw_items[:limit]
                else:
                    # 上游 /clips/auth-user 限制 limit <= 100
                    items = await client.my_clips(limit=100, offset=offset)
                    has_more = len(items) == 100 and bool(
                        await client.my_clips(limit=1, offset=offset + 100)
                    )
                return {
                    "status": "ok",
                    "action": "list",
                    "clips": [clip_summary(c) for c in items],
                    "count": len(items),
                    "limit": limit,
                    "offset": offset,
                    "has_more": has_more,
                }
            case "get":
                assert clip_id is not None
                clip = await client.get_clip(clip_id)
                return {"status": "ok", "action": "get", "clip": clip_metadata(clip)}
            case "download":
                assert clip_id is not None
                clip = await client.get_clip(clip_id)
                dest = out_dir or music_output_dir(get_settings().output_dir)
                info = await download_clip(
                    client,
                    clip,
                    dest,
                    audio_format=audio_format,
                    download_cover=download_cover,
                )
                payload: dict[str, Any] = {
                    "status": "ok",
                    "action": "download",
                    "clip": info["metadata"],
                    "files": info["files"],
                }
                if info.get("warnings"):
                    payload["warnings"] = info["warnings"]
                return payload
            case "rename":
                assert clip_id is not None and title is not None
                await client.update_clip(clip_id, title=title)
                return {
                    "status": "ok",
                    "action": "rename",
                    "clip_id": clip_id,
                    "title": title,
                }
            case "update":
                assert clip_id is not None
                updated = await update_clip_details(
                    client,
                    clip_id,
                    title=title,
                    lyrics=lyrics,
                    clear_lyrics=clear_lyrics,
                    privacy=privacy,
                    cover_image=Path(cover_image) if cover_image else None,
                    cover_prompt=cover_prompt,
                )
                return {"status": "ok", "action": "update", "clip": updated}
            case "delete":
                assert clip_id is not None
                await client.delete_clips([clip_id])
                return {
                    "status": "ok",
                    "action": "delete",
                    "clip_id": clip_id,
                    "deleted": True,
                }
            case _:
                raise ValueError(f"Unsupported music clip action: {action!r}")


async def manage_ingredients(
    *,
    action: str,
    kind: str | None = None,
    ingredient_id: str | None = None,
    clip_id: str | None = None,
    audio_path: str | None = None,
    remove_vocals: bool = False,
    title: str | None = None,
    lyrics: str | None = None,
    section: str | None = None,
    profile: str | None = None,
) -> dict[str, Any]:
    """统一管理 Flow Music 素材库：list / save / update / trim / delete。"""
    _, pdir, proxy = _resolve(profile)
    async with FlowMusicClient(pdir, proxy=proxy) as client:
        match action:
            case "list":
                items = await list_ingredients(client, kind=kind)
                return {
                    "status": "ok",
                    "action": "list",
                    "kind": kind,
                    "ingredients": items,
                    "count": len(items),
                }
            case "save":
                assert kind is not None
                item = await save_ingredient(
                    client,
                    kind,
                    clip_id=clip_id,
                    audio_path=Path(audio_path) if audio_path else None,
                    remove_vocals=remove_vocals,
                    title=title,
                    lyrics=lyrics,
                )
                return {"status": "ok", "action": "save", "ingredient": item}
            case "update":
                assert kind is not None and ingredient_id is not None
                item = await update_ingredient(
                    client, kind, ingredient_id, title=title, lyrics=lyrics
                )
                return {"status": "ok", "action": "update", "ingredient": item}
            case "trim":
                assert ingredient_id is not None and section is not None
                start_s, end_s = parse_section(section)
                item = await trim_ingredient(
                    client, ingredient_id, start_s, end_s, kind=kind
                )
                return {"status": "ok", "action": "trim", "ingredient": item}
            case "delete":
                assert kind is not None and ingredient_id is not None
                await delete_ingredient(client, kind, ingredient_id)
                return {
                    "status": "ok",
                    "action": "delete",
                    "kind": kind,
                    "ingredient_id": ingredient_id,
                    "deleted": True,
                }
            case _:
                raise ValueError(f"Unsupported music ingredient action: {action!r}")


async def manage_music_video(
    *,
    action: str,
    clip_id: str | None = None,
    video_id: str | None = None,
    preset: str = "modern",
    length_s: int = 8,
    conversation_id: str | None = None,
    model: str | None = None,
    download: bool = True,
    out_dir: Path | None = None,
    profile: str | None = None,
    wait: bool = True,
) -> dict[str, Any]:
    """创建或管理 Flow Music 短视频：template / social / quota / list / delete。"""
    if action in ("quota", "list", "delete"):
        _, pdir, proxy = _resolve(profile)
        async with FlowMusicClient(pdir, proxy=proxy) as client:
            match action:
                case "quota":
                    return {
                        "status": "ok",
                        "action": "quota",
                        "quota": await client.social_video_quota(),
                    }
                case "list":
                    items = await client.list_music_videos()
                    return {
                        "status": "ok",
                        "action": "list",
                        "videos": [music_video_metadata(v) for v in items],
                        "count": len(items),
                    }
                case _:
                    assert video_id is not None
                    await client.delete_music_video(video_id)
                    return {
                        "status": "ok",
                        "action": "delete",
                        "video_id": video_id,
                        "deleted": True,
                    }

    if action not in ("template", "social"):
        raise ValueError(f"Unsupported music video action: {action!r}")

    assert clip_id is not None
    dest = out_dir or music_output_dir(get_settings().output_dir)
    selected_model = model or DEFAULT_MUSIC_MODEL

    async def _run(client: FlowMusicClient, resolved: str) -> dict[str, Any]:
        credits_before = await _read_music_credit_balance(client)
        clip = await client.get_clip(clip_id)
        if action == "template":
            info = await create_template_video(
                client, clip, preset=preset, out_dir=dest, download=download
            )
        else:
            info = await create_social_video(
                client,
                clip,
                length_s=length_s,
                conversation_id=conversation_id,
                model=selected_model,
                out_dir=dest,
                download=download,
            )
        credits_after = await _read_music_credit_balance(client)
        spend = record_spend(
            profile=resolved,
            operation=f"music_video_{action}",
            credits_before=credits_before,
            credits_after=credits_after,
            model=None,
            media_id=clip_id,
            credit_pool="music",
        )
        return {"status": "ok", "action": action, **info, **spend}

    return await _submit(profile, "music_video", _run, wait=wait)
