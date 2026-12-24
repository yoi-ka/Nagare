"""MCP tools for image generation, upscaling, layered SVG, and layer decomposition."""

from pathlib import Path
from typing import Any

from core import get_settings
from flow.schemas import (
    ImageAspect,
    ImageResolution,
    TargetResolution,
    ThinkingLevel,
    is_media_uuid,
    resolve_image_model,
)
from services import default_project, flow_service

from ..server import server
from ._common import (
    DEFAULT_PROFILE,
    EntityNamesParam,
    ImageEntitiesParam,
    OutDirParam,
    OutFileParam,
    WaitParam,
    bad_param,
    guarded,
    log,
    resolve_and_validate_profile,
    resolve_image_references,
    resolve_out_dir,
    resolve_out_file,
    validate_project,
)


def _validate_image_thinking(
    thinking_level: str | None,
) -> tuple[str | None, dict[str, Any] | None]:
    if thinking_level is None:
        return None, None
    try:
        resolved = ThinkingLevel.from_cli(thinking_level)
    except ValueError:
        return (
            None,
            bad_param(
                "Invalid thinking_level",
                f"Expected one of {[t.value for t in ThinkingLevel]}, got {thinking_level!r}.",
            ),
        )
    return (resolved.value if resolved is not None else None), None


def _validate_image_resolution(
    resolution: str | None,
) -> tuple[str | None, dict[str, Any] | None]:
    if resolution is None:
        return None, None
    try:
        resolved = ImageResolution.from_cli(resolution)
    except ValueError:
        return (
            None,
            bad_param(
                "Invalid resolution",
                f"Expected one of {[r.value for r in ImageResolution]}, got {resolution!r}.",
            ),
        )
    return (resolved.value if resolved is not None else None), None


@server.tool(
    name="generate_image",
    description=(
        "Generate 1-4 images (defaults to account's default model; see list_models). "
        "Supports @AssetName mentions, reference_images (local paths or same-project UUIDs), "
        "and reference_entities + reference_entity_names."
    ),
)
@guarded
async def generate_image(
    prompt: str,
    model: str | None = None,
    aspect: str = "1:1",
    count: int = 1,
    reference_images: list[str] | None = None,
    reference_entities: ImageEntitiesParam = None,
    reference_entity_names: EntityNamesParam = None,
    profile: str = DEFAULT_PROFILE,
    project_id: str | None = None,
    project_name: str | None = None,
    thinking_level: str | None = None,
    resolution: str | None = None,
    out_file: OutFileParam = None,
    wait: WaitParam = True,
) -> dict[str, Any]:
    """生成 1-4 张图片，可选参考图、角色提及与分辨率/思考深度设置。"""
    if (proj_err := validate_project(project_id)) is not None:
        return proj_err
    if isinstance(output := resolve_out_file(out_file), dict):
        return output

    thinking_level, ui_err = _validate_image_thinking(thinking_level)
    if ui_err is not None:
        return ui_err
    resolution, res_err = _validate_image_resolution(resolution)
    if res_err is not None:
        return res_err

    refs: list[str] = []
    ref_paths: list[str] = []
    if reference_images:
        ref_data, err = resolve_image_references(reference_images)
        if err is not None:
            return err
        assert ref_data is not None
        refs = ref_data["refs"]
        ref_paths = ref_data["ref_paths"]

    resolved_profile = resolve_and_validate_profile(profile)
    if isinstance(resolved_profile, dict):
        return resolved_profile
    if model is not None:
        try:
            resolve_image_model(
                model, catalog=flow_service.get_cached_catalog(resolved_profile)
            )
        except ValueError as exc:
            return bad_param("Invalid Image Model", str(exc))
    project_id = default_project(project_id, project_name, resolved_profile)

    log.info(
        "mcp.tool.generate_image",
        prompt=prompt[:80],
        model=model,
        aspect=aspect,
        count=count,
        profile=resolved_profile,
    )

    return await flow_service.generate_image(
        prompt=prompt,
        model=model,
        aspect=aspect,
        count=count,
        refs=refs,
        ref_paths=ref_paths,
        reference_entities=reference_entities or (),
        reference_entity_names=reference_entity_names or (),
        thinking_level=thinking_level,
        resolution=resolution,
        profile=resolved_profile,
        project=project_id,
        project_name=project_name,
        output_file=output,
        wait=wait,
    )


@server.tool(
    name="upscale_image",
    description=(
        "Upscale a Flow image by media_id to '2k' or '4k' (4k requires Ultra; credit-free)."
    ),
)
@guarded
async def upscale_image(
    media_id: str,
    scale: str = "2k",
    project_id: str | None = None,
    out_dir: OutDirParam = None,
    out_file: OutFileParam = None,
    profile: str = DEFAULT_PROFILE,
) -> dict[str, Any]:
    """将已生成的 Flow 图片超分至 2K 或 4K。"""
    if not is_media_uuid(media_id):
        return bad_param(
            "Invalid Media ID", f"Media ID {media_id!r} is not a valid UUID"
        )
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

    try:
        TargetResolution.from_cli(scale)
    except ValueError as exc:
        return bad_param("Invalid Scale", str(exc))

    if isinstance(safe_out_dir := resolve_out_dir(out_dir), dict):
        return safe_out_dir
    checked_file = resolve_out_file(out_file)
    if isinstance(checked_file, dict):
        return checked_file
    safe_out_file = Path(checked_file) if checked_file is not None else None

    log.info("mcp.tool.upscale_image", media_id=media_id, scale=scale, profile=resolved)
    return await flow_service.upscale_image(
        media_id=media_id,
        scale=scale,
        project=project_id,
        out_dir=safe_out_dir,
        out_file=safe_out_file,
        profile=resolved,
    )


@server.tool(
    name="image_svg",
    description=(
        "Generate a layered editable-text SVG or download an existing one by media_id "
        "(provide exactly one of prompt or media_id)."
    ),
)
@guarded
async def image_svg(  # noqa: PLR0913
    prompt: str | None = None,
    media_id: str | None = None,
    base_image: str | None = None,
    reference_images: list[str] | None = None,
    aspect: str = "1:1",
    save_layers: bool = False,
    project_id: str | None = None,
    out_dir: OutDirParam = None,
    out_file: OutFileParam = None,
    profile: str = DEFAULT_PROFILE,
) -> dict[str, Any]:
    """生成分层 SVG 或按 media_id 下载已有分层 SVG。"""
    clean_prompt = prompt.strip() if prompt and prompt.strip() else None
    clean_media_id = media_id.strip() if media_id and media_id.strip() else None
    if bool(clean_prompt) == bool(clean_media_id):
        return bad_param("Invalid Input", "Provide exactly one of prompt or media_id.")

    if clean_media_id is not None:
        if not is_media_uuid(clean_media_id):
            return bad_param(
                "Invalid Media ID", f"Media ID {media_id!r} is not a valid UUID."
            )
        if base_image is not None or reference_images:
            return bad_param(
                "Invalid Input",
                "base_image and reference_images cannot be used with media_id.",
            )

    try:
        ImageAspect.from_cli(aspect.strip().lower())
    except ValueError as exc:
        return bad_param("Invalid Aspect", str(exc))

    if (proj_err := validate_project(project_id)) is not None:
        return proj_err

    if isinstance(safe_out_dir := resolve_out_dir(out_dir), dict):
        return safe_out_dir

    checked_file = resolve_out_file(out_file)
    if isinstance(checked_file, dict):
        return checked_file
    safe_out_file = Path(checked_file) if checked_file is not None else None

    resolved_profile = resolve_and_validate_profile(profile)
    if isinstance(resolved_profile, dict):
        return resolved_profile

    log.info(
        "mcp.tool.image_svg",
        mode="generate" if clean_prompt else "download",
        profile=resolved_profile,
    )
    return await flow_service.image_svg(
        prompt=clean_prompt,
        media_id=clean_media_id,
        base_image=base_image,
        reference_images=reference_images or (),
        aspect=aspect,
        save_layers=save_layers,
        project=project_id,
        out_dir=safe_out_dir,
        out_file=safe_out_file,
        profile=resolved_profile,
    )


@server.tool(
    name="image_layers",
    description=(
        "Decompose a local image file or Flow image UUID into separated raster layers."
    ),
)
@guarded
async def image_layers(
    source: str,
    prompt: str | None = None,
    project_id: str | None = None,
    out_dir: OutDirParam = None,
    profile: str = DEFAULT_PROFILE,
) -> dict[str, Any]:
    """将图片拆分为独立栅格图层。"""
    clean_source = source.strip()
    if not clean_source:
        return bad_param("Invalid Source", "source must not be empty.")

    if (proj_err := validate_project(project_id)) is not None:
        return proj_err

    if isinstance(safe_out_dir := resolve_out_dir(out_dir), dict):
        return safe_out_dir

    resolved_profile = resolve_and_validate_profile(profile)
    if isinstance(resolved_profile, dict):
        return resolved_profile

    resolved_project = project_id or get_settings().project_for(resolved_profile)
    if is_media_uuid(clean_source) and not resolved_project:
        return bad_param(
            "Project Required",
            f"Decomposing media {clean_source!r} requires 'project_id'.",
        )

    log.info("mcp.tool.image_layers", profile=resolved_profile)
    return await flow_service.image_layers(
        source=clean_source,
        prompt=prompt,
        project=resolved_project,
        out_dir=safe_out_dir,
        profile=resolved_profile,
    )
