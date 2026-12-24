"""MCP tools for video generation, upscaling, extension, and editing."""

from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from core import ConfigurationError
from flow.schemas import (
    EXTEND_MAX_DURATION,
    EXTEND_MIN_DURATION,
    MAX_EXTEND_REFERENCE_IMAGES,
    VIDEO_DURATION_CHOICES,
    EditVideoRequest,
    VideoAspect,
    VideoModel,
    is_media_uuid,
    resolve_video_model,
    validate_duration_for_model,
)
from services import default_project, flow_service
from services import resolve_extend_project as resolve_extend_project_service

from ..server import server
from ._common import (
    DEFAULT_PROFILE,
    EntityNamesParam,
    OutDirParam,
    OutFileParam,
    VideoEntitiesParam,
    WaitParam,
    bad_param,
    guarded,
    log,
    resolve_and_validate_profile,
    resolve_image_path,
    resolve_image_references,
    resolve_out_dir,
    resolve_out_file,
    validate_project,
)


def _build_video_media_inputs(
    *,
    mode: str,
    initial_frame: str | None,
    end_frame: str | None,
    reference_images: list[str] | None,
    reference_entities: list[str] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """校验并解析视频工具的帧/参考图输入。"""
    if reference_images and (initial_frame or end_frame):
        return None, bad_param(
            "Mutually Exclusive Arguments",
            "reference_images (for r2v) cannot be used alongside initial_frame or "
            "end_frame (for i2v).",
        )
    if mode == "i2v" and initial_frame is None:
        return None, bad_param(
            "Missing Start Image", "i2v (image-to-video) requires 'initial_frame'."
        )
    if mode == "r2v" and not reference_images and not reference_entities:
        return None, bad_param(
            "Missing References",
            "r2v (reference-to-video) requires 'reference_images' or 'reference_entities'.",
        )

    media: dict[str, Any] = {}
    for frame, ref_key, path_key, noun in (
        (initial_frame, "start_image_ref", "start_image", "Start"),
        (end_frame, "end_image_ref", "end_image", "End"),
    ):
        if frame is None:
            continue
        if is_media_uuid(frame):
            media[ref_key] = frame
            continue
        resolved, err = resolve_image_path(
            frame, title=f"Invalid {noun} Image", label=f"{noun} image path"
        )
        if err is not None:
            return None, err
        media[path_key] = resolved
    if reference_images:
        ref_data, err = resolve_image_references(reference_images)
        if err is not None:
            return None, err
        assert ref_data is not None
        if ref_data["refs"]:
            media["ref_names"] = ref_data["refs"]
        if ref_data["ref_paths"]:
            media["reference_images"] = ref_data["ref_paths"]
    return media, None


def _validate_video_source(
    source: str,
) -> tuple[dict[str, str] | None, dict[str, Any] | None]:
    """区分 Flow 媒体 UUID 与本地视频文件路径。"""
    if not source.strip():
        return None, bad_param("Invalid Source", "source must not be empty.")
    if is_media_uuid(source):
        return {"source_media_id": source}, None
    path = Path(source).expanduser().resolve()
    if not path.is_file():
        return None, bad_param(
            "Invalid Source Video",
            f"Source video '{source}' does not exist or is not a file.",
        )
    return {"source_video": str(path)}, None


def _validate_extend_options(
    *, aspect: str | None, reference_images: list[str] | None
) -> dict[str, Any] | None:
    if aspect is not None and aspect.lower() not in (
        "16:9",
        "9:16",
        "landscape",
        "portrait",
    ):
        return bad_param(
            "Invalid Aspect",
            f"video extend supports 16:9 or 9:16 (got {aspect!r}).",
        )
    if reference_images and len(reference_images) > MAX_EXTEND_REFERENCE_IMAGES:
        return bad_param(
            "Too Many Reference Images",
            f"video extend accepts at most {MAX_EXTEND_REFERENCE_IMAGES} reference_images "
            f"(got {len(reference_images)}).",
        )
    return None


def _resolve_ordered_references(
    reference_images: list[str],
) -> tuple[list[str] | None, dict[str, Any] | None]:
    """按传入顺序将参考图本地路径解析为规范路径。"""
    ordered: list[str] = []
    for ref in reference_images:
        if is_media_uuid(ref):
            return None, bad_param(
                "Local Path Required",
                "reference_images requires local file paths when local catalog is disabled.",
            )
        resolved, err = resolve_image_path(
            ref, title="Invalid Reference Image", label="Reference image path"
        )
        if err is not None:
            return None, err
        assert resolved is not None
        ordered.append(resolved)
    return ordered, None


def _resolve_clip_project(
    project: str | None,
    project_name: str | None,
    resolved_profile: str,
    source_frag: dict[str, str],
    verb: str = "Extending",
) -> tuple[str | None, dict[str, Any] | None]:
    try:
        resolved = resolve_extend_project_service(
            project_id=project,
            project_name=project_name,
            profile_name=resolved_profile,
            media_id=source_frag.get("source_media_id"),
        )
    except ValueError as exc:
        return None, bad_param("Default Project Belongs To Another Profile", str(exc))
    except ConfigurationError:
        return None, bad_param(
            "Missing Project",
            f"{verb} an existing Flow media UUID requires 'project_id'.",
        )
    return resolved, None


@server.tool(
    name="generate_video",
    description=(
        "Generate a video (mode: t2v/i2v/r2v; aspect: 9:16/16:9). "
        "i2v uses initial_frame/end_frame; r2v uses reference_images or "
        "reference_entities + reference_entity_names. Set max_credits to cap billed quote."
    ),
)
@guarded
async def generate_video(  # NOSONAR
    prompt: str,
    mode: str = "t2v",
    aspect: str = "9:16",
    initial_frame: str | None = None,
    end_frame: str | None = None,
    reference_images: list[str] | None = None,
    reference_entities: VideoEntitiesParam = None,
    reference_entity_names: EntityNamesParam = None,
    model: str | None = None,
    duration: int | None = None,
    resolution: str | None = None,
    count: int = 1,
    max_credits: Annotated[int | None, Field(ge=0)] = None,
    profile: str = DEFAULT_PROFILE,
    project_id: str | None = None,
    project_name: str | None = None,
    out_file: OutFileParam = None,
    wait: WaitParam = True,
) -> dict[str, Any]:
    """生成视频（t2v/i2v/r2v），支持帧图/参考图与积分上限校验。"""
    if (proj_err := validate_project(project_id)) is not None:
        return proj_err
    if max_credits is not None and max_credits < 0:
        return bad_param("Invalid max_credits", "max_credits must be >= 0.")
    if isinstance(output := resolve_out_file(out_file), dict):
        return output

    resolved_profile = resolve_and_validate_profile(profile)
    if isinstance(resolved_profile, dict):
        return resolved_profile

    cached_catalog = flow_service.get_cached_catalog(resolved_profile)
    if model is not None:
        try:
            resolve_video_model(model, catalog=cached_catalog)
        except ValueError as exc:
            return bad_param("Invalid Video Model", str(exc))

    if duration is not None:
        if duration not in VIDEO_DURATION_CHOICES:
            return bad_param(
                "Unsupported duration",
                f"duration must be one of {list(VIDEO_DURATION_CHOICES)} seconds; got {duration}",
            )
        effective = (
            resolve_video_model(model, catalog=cached_catalog)
            if model is not None
            else None
        )
        try:
            validate_duration_for_model(
                effective,
                duration,
                end_frame=mode == "i2v" and bool(end_frame),
                catalog=cached_catalog,
            )
        except ValueError as exc:
            return bad_param("Unsupported duration for model", str(exc))

    media, media_err = _build_video_media_inputs(
        mode=mode,
        initial_frame=initial_frame,
        end_frame=end_frame,
        reference_images=reference_images,
        reference_entities=reference_entities,
    )
    if media_err is not None:
        return media_err
    assert media is not None

    project_id = default_project(project_id, project_name, resolved_profile)

    log.info(
        "mcp.tool.generate_video",
        prompt=prompt[:80],
        mode=mode,
        aspect=aspect,
        profile=resolved_profile,
    )

    return await flow_service.generate_video(
        prompt=prompt,
        mode=mode,
        aspect=aspect,
        count=count,
        model=model,
        duration=duration,
        resolution=resolution,
        start_image=media.get("start_image"),
        start_image_ref=media.get("start_image_ref"),
        end_image=media.get("end_image"),
        end_image_ref=media.get("end_image_ref"),
        reference_images=media.get("reference_images", ()),
        ref_names=media.get("ref_names", ()),
        reference_entities=reference_entities or (),
        reference_entity_names=reference_entity_names or (),
        max_credits=max_credits,
        profile=resolved_profile,
        project=project_id,
        project_name=project_name,
        output_file=output,
        wait=wait,
    )


@server.tool(
    name="upscale_video",
    description=(
        "Upscale or export a Flow video by media_id to '4k' (Ultra; spends credits), "
        "'1080p', '720p', or '270p' (GIF). Set max_credits to cap billed quote."
    ),
)
@guarded
async def upscale_video(
    media_id: str,
    scale: str = "1080p",
    max_credits: Annotated[int | None, Field(ge=0)] = None,
    project_id: str | None = None,
    out_dir: OutDirParam = None,
    out_file: OutFileParam = None,
    profile: str = DEFAULT_PROFILE,
) -> dict[str, Any]:
    """将已生成的 Flow 视频导出/超分至指定清晰度。"""
    if not is_media_uuid(media_id):
        return bad_param(
            "Invalid Media ID", f"Media ID {media_id!r} is not a valid UUID"
        )
    if max_credits is not None and max_credits < 0:
        return bad_param("Invalid max_credits", "max_credits must be >= 0.")
    if (proj_err := validate_project(project_id)) is not None:
        return proj_err
    if out_dir is not None and out_file is not None:
        return bad_param(
            "Mutually Exclusive Arguments",
            "Pass either 'out_dir' or 'out_file', not both.",
        )

    resolved = resolve_and_validate_profile(profile)
    if isinstance(resolved, dict):
        return resolved

    scale_label = scale.strip().lower()
    from flow.http import VALID_VIDEO_SCALES

    if scale_label not in VALID_VIDEO_SCALES:
        msg = f"Scale must be one of {VALID_VIDEO_SCALES}, got {scale!r}"
        return bad_param("Invalid Scale", msg)

    if isinstance(safe_out_dir := resolve_out_dir(out_dir), dict):
        return safe_out_dir
    checked_file = resolve_out_file(out_file)
    if isinstance(checked_file, dict):
        return checked_file
    safe_out_file = Path(checked_file) if checked_file is not None else None

    log.info(
        "mcp.tool.upscale_video", media_id=media_id, scale=scale_label, profile=resolved
    )
    return await flow_service.upscale_video(
        media_id=media_id,
        scale=scale_label,
        max_credits=max_credits,
        project=project_id,
        out_dir=safe_out_dir,
        out_file=safe_out_file,
        profile=resolved,
    )


@server.tool(
    name="extend_video",
    description=(
        "Extend a local video or Flow clip UUID by 3-10s, with optional 0-3 "
        "reference_images, aspect (9:16/16:9), and max_credits cap. "
        "Clip UUIDs require project_id."
    ),
)
@guarded
async def extend_video(  # noqa: PLR0913
    source: str,
    prompt: str,
    duration: Annotated[
        int | None, Field(ge=EXTEND_MIN_DURATION, le=EXTEND_MAX_DURATION)
    ] = None,
    reference_images: list[str] | None = None,
    aspect: str | None = None,
    max_credits: Annotated[int | None, Field(ge=0)] = None,
    profile: str = DEFAULT_PROFILE,
    project_id: str | None = None,
    project_name: str | None = None,
    out_file: OutFileParam = None,
    wait: WaitParam = True,
) -> dict[str, Any]:
    """续写本地视频或 Flow 视频片段。"""
    if not prompt.strip():
        return bad_param("Invalid Prompt", "prompt must not be empty.")
    if (proj_err := validate_project(project_id)) is not None:
        return proj_err
    if isinstance(output := resolve_out_file(out_file), dict):
        return output
    source_frag, src_err = _validate_video_source(source)
    if src_err is not None:
        return src_err
    assert source_frag is not None
    opt_err = _validate_extend_options(aspect=aspect, reference_images=reference_images)
    if opt_err is not None:
        return opt_err

    ordered_refs: list[str] = []
    if reference_images:
        resolved_refs, ref_err = _resolve_ordered_references(reference_images)
        if ref_err is not None:
            return ref_err
        assert resolved_refs is not None
        ordered_refs = resolved_refs

    resolved_profile = resolve_and_validate_profile(profile)
    if isinstance(resolved_profile, dict):
        return resolved_profile
    project_id, proj_err = _resolve_clip_project(
        project_id, project_name, resolved_profile, source_frag
    )
    if proj_err is not None:
        return proj_err

    return await flow_service.extend_video(
        prompt=prompt,
        source_video=source_frag.get("source_video"),
        source_media_id=source_frag.get("source_media_id"),
        duration=duration,
        reference_images=ordered_refs,
        aspect=aspect,
        max_credits=max_credits,
        profile=resolved_profile,
        project=project_id,
        project_name=project_name,
        output_file=output,
        wait=wait,
    )


@server.tool(
    name="edit_video",
    description=(
        "Edit a local video or Flow clip UUID with a prompt, optional 0-5 reference_images, "
        "aspect (16:9/9:16), resolution (360p/720p), and max_credits cap. "
        "Clip UUIDs require project_id."
    ),
)
@guarded
async def edit_video(
    source: str,
    prompt: str,
    reference_images: list[str] | None = None,
    model: str | None = None,
    aspect: str | None = None,
    resolution: str | None = None,
    max_credits: Annotated[int | None, Field(ge=0)] = None,
    profile: str = DEFAULT_PROFILE,
    project_id: str | None = None,
    project_name: str | None = None,
    out_file: OutFileParam = None,
    wait: WaitParam = True,
) -> dict[str, Any]:
    """编辑本地视频或 Flow 视频片段。"""
    if (proj_err := validate_project(project_id)) is not None:
        return proj_err
    if isinstance(output := resolve_out_file(out_file), dict):
        return output
    source_frag, src_err = _validate_video_source(source)
    if src_err is not None:
        return src_err
    assert source_frag is not None

    norm_res = resolution.lower() if resolution is not None else None
    try:
        EditVideoRequest(
            prompt=prompt,
            source_video=(
                Path(source_frag["source_video"])
                if "source_video" in source_frag
                else None
            ),
            source_media_id=source_frag.get("source_media_id"),
            reference_images=tuple(Path(ref) for ref in reference_images or ()),
            model=VideoModel.from_cli(model) if model is not None else None,
            aspect=VideoAspect.from_cli(aspect) if aspect is not None else None,
            resolution=norm_res,
            max_credits=max_credits,
        )
    except ValueError as exc:
        return bad_param("Invalid Video Edit Request", str(exc))

    ordered_refs: list[str] = []
    if reference_images:
        resolved_refs, ref_err = _resolve_ordered_references(reference_images)
        if ref_err is not None:
            return ref_err
        assert resolved_refs is not None
        ordered_refs = resolved_refs

    resolved_profile = resolve_and_validate_profile(profile)
    if isinstance(resolved_profile, dict):
        return resolved_profile
    project_id, proj_err = _resolve_clip_project(
        project_id, project_name, resolved_profile, source_frag, verb="Editing"
    )
    if proj_err is not None:
        return proj_err

    return await flow_service.edit_video(
        prompt=prompt,
        source_video=source_frag.get("source_video"),
        source_media_id=source_frag.get("source_media_id"),
        reference_images=ordered_refs,
        model=model,
        aspect=aspect,
        resolution=norm_res,
        max_credits=max_credits,
        profile=resolved_profile,
        project=project_id,
        project_name=project_name,
        output_file=output,
        wait=wait,
    )
