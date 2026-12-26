"""Nagare 功能总入口（供 MCP 与本地脚本统一调用）。"""

import time
from collections.abc import Awaitable, Callable, Sequence
from functools import partial
from pathlib import Path
from typing import Any

import auth
from auth import FlowSessionOutcome, FlowSessionStatus
from core import (
    UUID_RE,
    AuthExpiredError,
    ConfigurationError,
    NextAction,
    get_settings,
    image_output_dir,
    outcome_members,
    video_output_dir,
)
from flow.client import FlowApiClient
from flow.http import plan_visibility, resolve_max_credits
from flow.protocol import get_cached_catalog, set_cached_catalog
from flow.schemas import (
    VOICES,
    EditVideoRequest,
    GenerateImageRequest,
    GenerateVideoRequest,
    ImageAspect,
    ImageRef,
    ImageResolution,
    MigratedExtendRequest,
    ModelCatalog,
    TargetResolution,
    ThinkingLevel,
    VideoAspect,
    VideoMode,
    VideoModel,
    VideoTier,
    resolve_image_model,
    resolve_video_model,
)

from . import music_service
from .credits import inspect_all_profiles as inspect_all_credit_profiles
from .credits import inspect_profile as inspect_credit_profile
from .credits import (
    parse_time_bound,
    read_credit_balance,
    read_spend_history,
    record_spend,
)
from .media_recovery import download_media as recover_media_service
from .media_trash import restore_media_service, trash_media_service
from .mentions import parse_mentions
from .metadata import (
    build_catalog,
    build_catalog_from_live,
    current_capabilities,
)
from .projects import (
    cache_list_result,
    cache_project_created,
    cache_project_deleted,
    cache_project_renamed,
    effective_project_ref,
    resolve_project,
)
from .runner import (
    execute_image_generation,
    execute_video_edit,
    execute_video_extend,
    execute_video_generation,
)
from .tasks import (
    TaskRecord,
    enforce_generation_rate_limit,
    error_payload_for,
    profile_lock,
    task_manager,
)

_TIER_CACHE: dict[str, tuple[float, int | None]] = {}
_TIER_CACHE_TTL_S = 600.0

_AUTH_STATUS_ENVELOPES: dict[
    FlowSessionOutcome, tuple[str, str, int, NextAction, str]
] = {
    FlowSessionOutcome.PROFILE_UNAVAILABLE: (
        "profile-unavailable",
        "Profile cookies could not be read",
        409,
        "retry",
        "Failed to read local cookies. Close any Chrome window using this profile, then retry.",
    ),
    FlowSessionOutcome.VERIFICATION_ERROR: (
        "verification-error",
        "Flow session verification failed",
        503,
        "retry",
        "Could not verify the Flow session. Check connectivity and retry.",
    ),
}


def _auth_status_error(status: FlowSessionStatus) -> dict[str, Any] | None:
    spec = _AUTH_STATUS_ENVELOPES.get(status.outcome)
    if spec is None:
        return None
    slug, title, http_status, next_action, hint = spec
    return {
        "type": f"urn:nagare:error:{slug}",
        "title": title,
        "status": http_status,
        "detail": status.detail,
        "message": status.detail,
        **outcome_members("no", next_action),
        "remediation_hint": hint,
    }


def _character_to_dict(char: Any) -> dict[str, Any]:
    return {
        "entity_id": char.entity_id,
        "display_name": char.display_name,
        "project_id": char.project_id,
        "workflow_ids": list(char.workflow_ids),
        "voice": char.voice,
        "personality": char.personality,
        "thumbnail_media_id": char.thumbnail_media_id,
    }


def resolve_profile(profile: str | None = None) -> str:
    target = None if profile in (None, "default") else profile
    return auth.resolve_profile(target)


# ------------------------------------------------------------------
# 系统与认证
# ------------------------------------------------------------------


def _get_cached_tier(profile: str) -> tuple[bool, int | None]:
    entry = _TIER_CACHE.get(profile)
    if entry is None:
        return False, None
    expires_at, tier = entry
    if time.monotonic() >= expires_at:
        _TIER_CACHE.pop(profile, None)
        return False, None
    return True, tier


async def _fetch_catalog_and_tier(
    *, profile: str | None = None, refresh: bool = False
) -> tuple[ModelCatalog, int | None]:
    """获取当前账号的实时模型目录与档位（优先缓存，再单次会话读取 RPC）。"""
    resolved = resolve_profile(profile)
    if not refresh:
        cached_catalog = get_cached_catalog(resolved)
        has_tier, cached_tier = _get_cached_tier(resolved)
        if cached_catalog is not None and has_tier:
            return cached_catalog, cached_tier
    profile_dir = auth.profile_dir(resolved)
    async with profile_lock(resolved):
        async with FlowApiClient(profile_dir=profile_dir) as client:
            catalog = await client.get_model_catalog()
            credits_info = await client.get_credits()
    set_cached_catalog(resolved, catalog)
    _TIER_CACHE[resolved] = (
        time.monotonic() + _TIER_CACHE_TTL_S,
        credits_info.tier_code,
    )
    return catalog, credits_info.tier_code


async def fetch_model_catalog(
    *, profile: str | None = None, refresh: bool = False
) -> ModelCatalog:
    """获取当前账号的实时模型目录（优先缓存，再走页面 RPC）。"""
    catalog, _ = await _fetch_catalog_and_tier(profile=profile, refresh=refresh)
    return catalog


async def list_models(
    *, profile: str | None = None, refresh: bool = False
) -> dict[str, Any]:
    """返回模型目录（优先实时 HTrJv 目录，失败时回退静态目录；已登录时附带音乐模型）。"""
    resolved = resolve_profile(profile)
    try:
        catalog, tier = await _fetch_catalog_and_tier(
            profile=resolved, refresh=refresh
        )
        result = build_catalog_from_live(catalog, tier=tier)
    except Exception as exc:  # noqa: BLE001
        result = build_catalog()
        result["live_error"] = f"{type(exc).__name__}: {exc}"
    if (music_models := await music_service.music_models_optional(profile=resolved)) is not None:
        result["music_models"] = music_models
    return result


def capabilities(*, no_spend: bool = False) -> dict[str, Any]:
    return current_capabilities(no_spend=no_spend)


def validate_time_range(since: str | None, until: str | None) -> None:
    """校验 since/until 时间边界格式与先后顺序，非法时抛出 ValueError。"""
    since_dt = parse_time_bound(since, end=False) if since is not None else None
    until_dt = parse_time_bound(until, end=True) if until is not None else None
    if since_dt is not None and until_dt is not None and since_dt > until_dt:
        raise ValueError("'since' must be earlier than or equal to 'until'.")


def credit_history(
    *,
    profile: str | None = None,
    limit: int = 50,
    since: str | None = None,
    until: str | None = None,
) -> dict[str, Any]:
    """读取本地消费账本记录（不启动浏览器）。"""
    return read_spend_history(profile=profile, limit=limit, since=since, until=until)


async def get_credits(
    *,
    profile: str | None = None,
    all_profiles: bool = False,
    refresh: bool = False,
    history_limit: int = 0,
    history_only: bool = False,
    since: str | None = None,
    until: str | None = None,
) -> dict[str, Any]:
    effective_limit = history_limit or (50 if (history_only or since or until) else 0)
    if history_only:
        target = None if all_profiles else resolve_profile(profile)
        return read_spend_history(
            profile=target, limit=effective_limit, since=since, until=until
        )
    if all_profiles:
        result = await inspect_all_credit_profiles(refresh=refresh)
        if effective_limit > 0:
            result["spend_history"] = read_spend_history(
                profile=None, limit=effective_limit, since=since, until=until
            )
        return result
    resolved = resolve_profile(profile)
    async with profile_lock(resolved):
        result = await inspect_credit_profile(resolved, refresh=refresh)
    if effective_limit > 0:
        result["spend_history"] = read_spend_history(
            profile=resolved, limit=effective_limit, since=since, until=until
        )
    if (music_credits := await music_service.music_credits_optional(profile=resolved)) is not None:
        result["music_credits"] = music_credits
    return result


async def auth_status(*, profile: str | None = None) -> dict[str, Any]:
    resolved = resolve_profile(profile)
    profile_dir = auth.profile_dir(resolved)
    music = await music_service.music_auth_status(profile=resolved)
    if get_settings().browser_cdp_url:
        async with profile_lock(resolved):
            async with FlowApiClient(profile_dir=profile_dir) as client:
                info = await client.get_credits()
        return {
            "status": "authenticated",
            "profile": resolved,
            "user_email": None,
            "credits": info.credits,
            "music": music,
        }

    async with profile_lock(resolved):
        status = await auth.verify_flow_profile(profile_dir, source="service")
    if status.authenticated:
        return {
            "status": "authenticated",
            "profile": resolved,
            "user_email": status.user_email,
            "music": music,
        }

    error = _auth_status_error(status) or {
        **error_payload_for(AuthExpiredError(status.detail)),
        "status": 401,
        "charged": "no",
        "remediation_hint": "Sign in again in the browser/CDP session or refresh the profile.",
    }
    return {
        "status": status.outcome.value,
        "profile": resolved,
        "music": music,
        "error": error,
    }


# ------------------------------------------------------------------
# 项目管理
# ------------------------------------------------------------------


async def manage_project(
    *,
    action: str,
    project: str | None = None,
    title: str | None = None,
    limit: int = 21,
    profile: str | None = None,
) -> dict[str, Any]:
    """统一执行项目 list / create / rename / delete（均 0 积分）。"""
    resolved = resolve_profile(profile)
    profile_dir = get_settings().profile_subdir(resolved)
    async with profile_lock(resolved), FlowApiClient(profile_dir=profile_dir) as client:
        if action == "list":
            items = await client.list_projects(limit=limit)
            cache_list_result(resolved, items, limit=limit)
            return {
                "status": "ok",
                "action": "list",
                "projects": [
                    {"project_id": p.project_id, "title": p.title} for p in items
                ],
                "count": len(items),
            }
        if action == "create":
            created = await client.create_project(title=title)
            cache_project_created(resolved, created)
            return {
                "status": "ok",
                "action": "create",
                "project_id": created.project_id,
                "title": created.title,
            }
        if action == "rename":
            assert project is not None and title is not None
            target = await resolve_project(
                client,
                profile=resolved,
                project=project,
                allow_create=False,
                allow_recent=False,
                use_default=False,
            )
            await client.rename_project(target.project_id, title)
            cache_project_renamed(resolved, target.project_id, title)
            return {
                "status": "ok",
                "action": "rename",
                "project_id": target.project_id,
                "title": title,
            }
        if action == "delete":
            assert project is not None
            target = await resolve_project(
                client,
                profile=resolved,
                project=project,
                allow_create=False,
                allow_recent=False,
                use_default=False,
            )
            await client.delete_project(target.project_id)
            cache_project_deleted(resolved, target.project_id)
            return {
                "status": "ok",
                "action": "delete",
                **target.result_fields(),
                "deleted": True,
            }
    raise ConfigurationError(detail=f"Unsupported project action: {action!r}")


# ------------------------------------------------------------------
# 图片生成、超分与 Nano Banana 3 SVG / 分层
# ------------------------------------------------------------------


async def generate_image(  # noqa: PLR0913
    *,
    prompt: str,
    model: str | None = None,
    aspect: str = "1:1",
    count: int = 1,
    refs: Sequence[str] = (),
    ref_paths: Sequence[Path | str] = (),
    reference_entities: Sequence[str] = (),
    reference_entity_names: Sequence[str] = (),
    thinking_level: str | None = None,
    resolution: str | None = None,
    profile: str | None = None,
    project: str | None = None,
    output_file: Path | str | None = None,
    wait: bool = True,
) -> dict[str, Any]:
    resolved = resolve_profile(profile)
    await enforce_generation_rate_limit("generate_image")
    cached_catalog = get_cached_catalog(resolved)
    req = GenerateImageRequest(
        prompt=prompt,
        aspect=ImageAspect.from_cli(aspect),
        model=(
            resolve_image_model(model, catalog=cached_catalog)
            if model is not None
            else None
        ),
        refs=tuple(ImageRef(r) for r in refs),
        ref_paths=tuple(Path(p) for p in ref_paths),
        reference_entities=tuple(reference_entities),
        reference_entity_names=tuple(reference_entity_names),
        count=count,
        thinking_level=(
            ThinkingLevel.from_cli(thinking_level) if thinking_level else None
        ),
        resolution=ImageResolution.from_cli(resolution) if resolution else None,
    )
    task_type = "i2i" if (req.refs or req.ref_paths) else "t2i"
    out_path = Path(output_file) if output_file is not None else None
    return await task_manager.submit(
        profile=resolved,
        task_type=task_type,
        runner=partial(
            execute_image_generation,
            profile_name=resolved,
            req=req,
            project=project,
            output_file=out_path,
        ),
        wait=wait,
    )


async def _run_upscale(
    *,
    kind: str,
    profile: str | None,
    media_id: str,
    project: str | None,
    out_dir: Path | None,
    out_file: Path | None = None,
    scale_label: str,
    ext: str,
    upscale: Callable[[FlowApiClient, str, Path], Awaitable[Any]],
) -> dict[str, Any]:
    resolved = resolve_profile(profile)
    settings = get_settings()
    if not effective_project_ref(project, resolved):
        raise ConfigurationError(
            detail=f"project is required to upscale {kind} {media_id!r}.",
            remediation_hint="Pass 'project' (name or UUID) or set NAGARE_PROJECT.",
        )

    profile_dir = settings.profile_subdir(resolved)
    if out_file is not None:
        out_path = out_file
    else:
        target_dir = out_dir or (
            image_output_dir(settings.output_dir)
            if kind == "image"
            else video_output_dir(settings.output_dir)
        )
        out_path = target_dir / f"{media_id}_{scale_label}.{ext}"

    visibility = plan_visibility(settings.browser_visibility)
    async with (
        profile_lock(resolved),
        FlowApiClient(
            profile_dir=profile_dir,
            visibility=visibility,
            out_dir=settings.output_dir,
            settings=settings,
        ) as client,
    ):
        resolved_proj = await resolve_project(
            client,
            profile=resolved,
            project=project,
            allow_create=False,
            allow_recent=False,
        )
        credits_before = await read_credit_balance(client)
        target = await upscale(client, resolved_proj.project_id, out_path)
        credits_after = await read_credit_balance(client)

    spend = record_spend(
        profile=resolved,
        operation=f"upscale_{kind}",
        credits_before=credits_before,
        credits_after=credits_after,
        model=scale_label,
        project_id=resolved_proj.project_id,
        media_id=media_id,
    )
    target_path = Path(str(target))
    return {
        "status": "ok",
        "media_id": media_id,
        **resolved_proj.result_fields(),
        "scale": scale_label,
        "path": str(target),
        "size_bytes": target_path.stat().st_size if target_path.exists() else 0,
        **spend,
    }


async def upscale_image(
    *,
    media_id: str,
    scale: str = "2k",
    project: str | None = None,
    out_dir: Path | None = None,
    out_file: Path | str | None = None,
    profile: str | None = None,
) -> dict[str, Any]:
    resolution = TargetResolution.from_cli(scale)
    resolved_file = Path(out_file).expanduser() if out_file is not None else None
    return await _run_upscale(
        kind="image",
        profile=profile,
        media_id=media_id,
        project=project,
        out_dir=out_dir,
        out_file=resolved_file,
        scale_label=scale.strip().lower(),
        ext="png",
        upscale=lambda client, project_id, out_path: client.upsample_image(
            media_id=media_id,
            project_id=project_id,
            target_resolution=resolution,
            out_path=out_path,
        ),
    )


async def image_svg(  # noqa: PLR0913
    *,
    prompt: str | None = None,
    media_id: str | None = None,
    base_image: str | None = None,
    reference_images: Sequence[str] = (),
    aspect: str = "1:1",
    save_layers: bool = False,
    project: str | None = None,
    out_dir: Path | None = None,
    out_file: Path | None = None,
    profile: str | None = None,
) -> dict[str, Any]:
    resolved = resolve_profile(profile)
    if prompt is not None:
        await enforce_generation_rate_limit("image_svg")
    settings = get_settings()
    target_dir = out_dir or image_output_dir(settings.output_dir)
    profile_dir = settings.profile_subdir(resolved)
    resolved_aspect = ImageAspect.from_cli(aspect.strip().lower())

    async with (
        profile_lock(resolved),
        FlowApiClient(profile_dir=profile_dir, out_dir=settings.output_dir) as client,
    ):
        if media_id is not None:
            project_info = None
            if effective_project_ref(project, resolved) is not None:
                project_info = await resolve_project(
                    client,
                    profile=resolved,
                    project=project,
                    allow_create=False,
                    allow_recent=False,
                )
            res = await client.download_svg(
                media_id=media_id,
                project_id=project_info.project_id if project_info else None,
                out_path=out_file,
                out_dir=target_dir,
                save_layers=save_layers,
            )
            if project_info is not None:
                return {**res, **project_info.result_fields(project_id=res.get("project_id"))}
            return res
        assert prompt is not None
        credits_before = await read_credit_balance(client)
        project_info = await resolve_project(
            client,
            profile=resolved,
            project=project,
            allow_create=True,
            allow_recent=True,
        )
        res = await client.generate_svg(
            project_id=project_info.project_id,
            prompt=prompt,
            aspect=resolved_aspect,
            base_image=base_image,
            reference_images=tuple(reference_images),
            out_path=out_file,
            out_dir=target_dir,
            save_layers=save_layers,
        )
        credits_after = await read_credit_balance(client)
    spend = record_spend(
        profile=resolved,
        operation="image_svg",
        credits_before=credits_before,
        credits_after=credits_after,
        project_id=project_info.project_id,
        media_id=res.get("media_id"),
        prompt=prompt,
    )
    return {**res, **project_info.result_fields(project_id=res.get("project_id")), **spend}


async def image_layers(
    *,
    source: str,
    prompt: str | None = None,
    project: str | None = None,
    out_dir: Path | None = None,
    profile: str | None = None,
) -> dict[str, Any]:
    resolved = resolve_profile(profile)
    await enforce_generation_rate_limit("image_layers")
    settings = get_settings()
    target_dir = out_dir or (image_output_dir(settings.output_dir) / "layers")
    is_remote = bool(UUID_RE.fullmatch(source))
    if is_remote and not effective_project_ref(project, resolved):
        raise ConfigurationError(
            detail=f"project is required to decompose media {source!r}.",
            remediation_hint="Pass 'project' (name or UUID) or set NAGARE_PROJECT.",
        )
    profile_dir = settings.profile_subdir(resolved)

    async with (
        profile_lock(resolved),
        FlowApiClient(profile_dir=profile_dir, out_dir=settings.output_dir) as client,
    ):
        credits_before = await read_credit_balance(client)
        project_info = await resolve_project(
            client,
            profile=resolved,
            project=project,
            allow_create=not is_remote,
            allow_recent=not is_remote,
        )
        res = await client.decompose_image_layers(
            project_id=project_info.project_id,
            source=source,
            prompt=prompt,
            out_dir=target_dir,
        )
        credits_after = await read_credit_balance(client)
    spend = record_spend(
        profile=resolved,
        operation="image_layers",
        credits_before=credits_before,
        credits_after=credits_after,
        project_id=project_info.project_id,
        media_id=res.get("source_media_id"),
        prompt=prompt,
    )
    return {**res, **project_info.result_fields(project_id=res.get("project_id")), **spend}


# ------------------------------------------------------------------
# 视频生成、超分、续写与编辑
# ------------------------------------------------------------------


async def generate_video(  # noqa: PLR0913
    *,
    prompt: str,
    mode: str = "t2v",
    aspect: str = "9:16",
    count: int = 1,
    model: str | None = None,
    duration: int | None = None,
    resolution: str | None = None,
    start_image: Path | str | None = None,
    start_image_ref: str | None = None,
    end_image: Path | str | None = None,
    end_image_ref: str | None = None,
    reference_images: Sequence[Path | str] = (),
    ref_names: Sequence[str] = (),
    reference_entities: Sequence[str] = (),
    reference_entity_names: Sequence[str] = (),
    max_credits: int | None = None,
    profile: str | None = None,
    project: str | None = None,
    output_file: Path | str | None = None,
    wait: bool = True,
) -> dict[str, Any]:
    video_mode = VideoMode(mode)
    if video_mode is VideoMode.I2V and parse_mentions(prompt):
        raise ConfigurationError(
            detail="i2v mode does not support @Name mentions in prompt.",
            remediation_hint=(
                "Remove @Name and describe the subject visually, or use mode='r2v'."
            ),
        )
    resolved = resolve_profile(profile)
    await enforce_generation_rate_limit("generate_video")
    cached_catalog = get_cached_catalog(resolved)
    req = GenerateVideoRequest(
        prompt=prompt,
        mode=video_mode,
        aspect=VideoAspect.from_cli(aspect),
        tier=VideoTier.FAST,
        model=resolve_video_model(model, catalog=cached_catalog) if model else None,
        duration=duration,
        resolution=resolution,
        count=count,
        start_image=Path(start_image) if start_image else None,
        start_image_ref_id=start_image_ref,
        end_image=Path(end_image) if end_image else None,
        end_image_ref_id=end_image_ref,
        reference_images=tuple(Path(p) for p in reference_images),
        ref_names=tuple(ref_names),
        reference_entities=tuple(reference_entities),
        reference_entity_names=tuple(reference_entity_names),
        max_credits=max_credits,
    )
    out_path = Path(output_file) if output_file is not None else None
    return await task_manager.submit(
        profile=resolved,
        task_type=mode,
        runner=partial(
            execute_video_generation,
            profile_name=resolved,
            req=req,
            project=project,
            output_file=out_path,
        ),
        wait=wait,
    )


async def upscale_video(
    *,
    media_id: str,
    scale: str = "1080p",
    max_credits: int | None = None,
    project: str | None = None,
    out_dir: Path | None = None,
    out_file: Path | str | None = None,
    profile: str | None = None,
) -> dict[str, Any]:
    resolved = resolve_profile(profile)
    effective_cap = resolve_max_credits(
        max_credits, get_settings().max_credits_for(resolved)
    )
    scale_label = scale.strip().lower()
    resolved_file = Path(out_file).expanduser() if out_file is not None else None
    return await _run_upscale(
        kind="video",
        profile=resolved,
        media_id=media_id,
        project=project,
        out_dir=out_dir,
        out_file=resolved_file,
        scale_label=scale_label,
        ext="gif" if scale_label == "270p" else "mp4",
        upscale=lambda client, project_id, out_path: client.upsample_video(
            media_id=media_id,
            project_id=project_id,
            scale=scale_label,
            max_credits=effective_cap,
            out_path=out_path,
        ),
    )


async def extend_video(  # noqa: PLR0913
    *,
    prompt: str,
    source_video: Path | str | None = None,
    source_media_id: str | None = None,
    duration: int | None = None,
    reference_images: Sequence[Path | str] = (),
    aspect: str | None = None,
    max_credits: int | None = None,
    profile: str | None = None,
    project: str | None = None,
    output_file: Path | str | None = None,
    wait: bool = True,
) -> dict[str, Any]:
    resolved = resolve_profile(profile)
    await enforce_generation_rate_limit("extend_video")
    req = MigratedExtendRequest(
        prompt=prompt,
        source_video=Path(source_video) if source_video else None,
        source_media_id=source_media_id,
        duration=duration,
        reference_images=tuple(Path(p) for p in reference_images),
        aspect=aspect,
        max_credits=max_credits,
    )
    out_path = Path(output_file) if output_file is not None else None
    return await task_manager.submit(
        profile=resolved,
        task_type="extend",
        runner=partial(
            execute_video_extend,
            profile_name=resolved,
            req=req,
            project=project,
            output_file=out_path,
        ),
        wait=wait,
    )


async def edit_video(  # noqa: PLR0913
    *,
    prompt: str,
    source_video: Path | str | None = None,
    source_media_id: str | None = None,
    reference_images: Sequence[Path | str] = (),
    model: str | None = None,
    aspect: str | None = None,
    resolution: str | None = None,
    max_credits: int | None = None,
    profile: str | None = None,
    project: str | None = None,
    output_file: Path | str | None = None,
    wait: bool = True,
) -> dict[str, Any]:
    resolved = resolve_profile(profile)
    await enforce_generation_rate_limit("edit_video")
    req = EditVideoRequest(
        prompt=prompt,
        source_video=Path(source_video) if source_video else None,
        source_media_id=source_media_id,
        reference_images=tuple(Path(p) for p in reference_images),
        model=VideoModel.from_cli(model) if model is not None else None,
        aspect=VideoAspect.from_cli(aspect) if aspect else None,
        resolution=resolution.lower() if resolution else None,
        max_credits=max_credits,
    )
    out_path = Path(output_file) if output_file is not None else None
    return await task_manager.submit(
        profile=resolved,
        task_type="edit",
        runner=partial(
            execute_video_edit,
            profile_name=resolved,
            req=req,
            project=project,
            output_file=out_path,
        ),
        wait=wait,
    )


# ------------------------------------------------------------------
# 媒体恢复与回收站
# ------------------------------------------------------------------


async def download_media(
    *,
    media_id: str,
    project: str | None = None,
    out_dir: Path | None = None,
    profile: str | None = None,
) -> dict[str, Any]:
    resolved = resolve_profile(profile)
    async with profile_lock(resolved):
        result = await recover_media_service(
            media_id=media_id,
            project=project,
            profile=resolved,
            out_dir=out_dir,
        )
    payload: dict[str, Any] = {
        "status": "ok",
        "media_id": result.media_id,
        "workflow_id": result.workflow_id,
        "profile": result.profile_name,
        "project_id": result.project_id,
        "path": str(result.path),
        "size_bytes": result.bytes,
    }
    if result.project_name:
        payload["project_name"] = result.project_name
    return payload


async def trash_media(
    *,
    media_id: str,
    project: str | None = None,
    profile: str | None = None,
) -> dict[str, Any]:
    resolved = resolve_profile(profile)
    async with profile_lock(resolved):
        res = await trash_media_service(
            media_id, profile=resolved, project=project, route="media.trash"
        )
    return res.as_json()


async def restore_media(
    *,
    media_id: str,
    project: str | None = None,
    profile: str | None = None,
) -> dict[str, Any]:
    resolved = resolve_profile(profile)
    async with profile_lock(resolved):
        res = await restore_media_service(
            media_id, profile=resolved, project=project, route="media.restore"
        )
    return res.as_json()


# ------------------------------------------------------------------
# 角色管理
# ------------------------------------------------------------------


async def list_characters(
    project: str | None, *, profile: str | None = None
) -> dict[str, Any]:
    resolved = resolve_profile(profile)
    if not effective_project_ref(project, resolved):
        raise ConfigurationError(
            detail="project is required to list characters.",
            remediation_hint="Pass 'project' (name or UUID) or set NAGARE_PROJECT.",
        )
    profile_dir = get_settings().profile_subdir(resolved)
    async with profile_lock(resolved), FlowApiClient(profile_dir=profile_dir) as client:
        resolved_proj = await resolve_project(
            client,
            profile=resolved,
            project=project,
            allow_create=False,
            allow_recent=False,
        )
        chars = await client.list_characters(resolved_proj.project_id)
    return {
        "status": "ok",
        **resolved_proj.result_fields(),
        "characters": [_character_to_dict(c) for c in chars],
        "count": len(chars),
    }


async def list_voices(
    project: str | None = None, *, profile: str | None = None
) -> dict[str, Any]:
    resolved_proj = None
    if project is None:
        voices = VOICES
    else:
        resolved = resolve_profile(profile)
        profile_dir = get_settings().profile_subdir(resolved)
        async with (
            profile_lock(resolved),
            FlowApiClient(profile_dir=profile_dir) as client,
        ):
            resolved_proj = await resolve_project(
                client,
                profile=resolved,
                project=project,
                allow_create=False,
                allow_recent=False,
                use_default=False,
            )
            voices = tuple(await client.list_voices(resolved_proj.project_id))
    payload: dict[str, Any] = {
        "status": "ok",
        "voices": [
            {"name": v.name, "description": v.description, "sample_url": v.sample_url}
            for v in voices
        ],
        "count": len(voices),
    }
    if resolved_proj is not None:
        payload.update(resolved_proj.result_fields())
    return payload


async def get_character(
    project: str | None,
    *,
    entity_id: str | None = None,
    name: str | None = None,
    profile: str | None = None,
) -> dict[str, Any]:
    resolved = resolve_profile(profile)
    if not effective_project_ref(project, resolved):
        raise ConfigurationError(
            detail="project is required to inspect a character.",
            remediation_hint="Pass 'project' (name or UUID) or set NAGARE_PROJECT.",
        )
    profile_dir = get_settings().profile_subdir(resolved)
    async with profile_lock(resolved), FlowApiClient(profile_dir=profile_dir) as client:
        resolved_proj = await resolve_project(
            client,
            profile=resolved,
            project=project,
            allow_create=False,
            allow_recent=False,
        )
        char = await client.get_character(
            resolved_proj.project_id, entity_id=entity_id, name=name
        )
    return {
        "status": "ok",
        **resolved_proj.result_fields(),
        "character": _character_to_dict(char),
    }


async def create_character(
    project: str | None,
    name: str,
    portrait: Path | str,
    *,
    body: Path | str | None = None,
    voice: str | None = None,
    personality: str | None = None,
    profile: str | None = None,
) -> dict[str, Any]:
    resolved = resolve_profile(profile)
    if not effective_project_ref(project, resolved):
        raise ConfigurationError(
            detail="project is required to create a character.",
            remediation_hint="Pass 'project' (name or UUID) or set NAGARE_PROJECT.",
        )
    profile_dir = get_settings().profile_subdir(resolved)
    async with profile_lock(resolved), FlowApiClient(profile_dir=profile_dir) as client:
        resolved_proj = await resolve_project(
            client,
            profile=resolved,
            project=project,
            allow_create=False,
            allow_recent=False,
        )
        created = await client.create_character_from_files(
            resolved_proj.project_id,
            name=name,
            portrait=portrait,
            body=body,
            voice=voice,
            personality=personality,
        )
    return {
        "status": "ok",
        **resolved_proj.result_fields(),
        "character": {
            "entity_id": created.entity_id,
            "display_name": name,
            "voice": voice,
            "workflow_ids": list(created.workflow_ids),
            "primary_media_ids": list(created.media_ids),
        },
    }


# ------------------------------------------------------------------
# 异步任务控制
# ------------------------------------------------------------------


def get_task(task_id: str) -> TaskRecord | None:
    return task_manager.get(task_id)


def task_payload(task: TaskRecord) -> dict[str, Any]:
    return task_manager.payload_for(task)


async def cancel_task(task_id: str) -> TaskRecord | None:
    return await task_manager.cancel(task_id)


async def drain_tasks() -> None:
    await task_manager.drain()
