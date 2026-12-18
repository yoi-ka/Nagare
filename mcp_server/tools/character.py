"""MCP tools for Flow Character entities."""

from pathlib import Path
from typing import Any

from flow.schemas import canonical_voice, is_media_uuid
from services import flow_service

from ..server import server
from ._common import (
    DEFAULT_PROFILE,
    bad_param,
    guarded,
    log,
    resolve_and_validate_profile,
    resolve_image_path,
    validate_project,
)


@server.tool(
    name="character_list",
    description=(
        "List saved characters in a project "
        "(returns entity_id, display_name, voice, personality, thumbnail_media_id)."
    ),
)
@guarded
async def character_list(
    project_id: str,
    profile: str = DEFAULT_PROFILE,
) -> dict[str, Any]:
    """列出项目内的 Flow 角色实体。"""
    if (bad := validate_project(project_id)) is not None:
        return bad
    log.info("mcp.tool.character_list", project_id=project_id, profile=profile)
    resolved = resolve_and_validate_profile(profile)
    if isinstance(resolved, dict):
        return resolved
    return await flow_service.list_characters(project_id, profile=resolved)


@server.tool(
    name="character_voices",
    description=(
        "List available character TTS voices. "
        "Pass project_id for live voices, or omit for static presets."
    ),
)
@guarded
async def character_voices(
    project_id: str | None = None,
    profile: str = DEFAULT_PROFILE,
) -> dict[str, Any]:
    """列出角色预设语音列表；传入 project_id 时通过 Zzl0ze 实时读取。"""
    if project_id is None:
        return await flow_service.list_voices()
    if (bad := validate_project(project_id)) is not None:
        return bad
    resolved = resolve_and_validate_profile(profile)
    if isinstance(resolved, dict):
        return resolved
    return await flow_service.list_voices(project_id, profile=resolved)


@server.tool(
    name="character_show",
    description="Show one saved character by entity_id or exact name (provide exactly one).",
)
@guarded
async def character_show(
    project_id: str,
    entity_id: str | None = None,
    name: str | None = None,
    profile: str = DEFAULT_PROFILE,
) -> dict[str, Any]:
    """按 entity_id 或精确名称查询单个角色。"""
    if (bad := validate_project(project_id)) is not None:
        return bad
    if (entity_id is None) == (name is None):
        return bad_param(
            "Ambiguous Character Selector",
            "Provide exactly one of 'entity_id' or 'name'.",
        )
    log.info(
        "mcp.tool.character_show",
        project_id=project_id,
        by="id" if entity_id else "name",
    )
    resolved = resolve_and_validate_profile(profile)
    if isinstance(resolved, dict):
        return resolved
    return await flow_service.get_character(
        project_id, entity_id=entity_id, name=name, profile=resolved
    )


def _resolve_character_image(
    raw: str, *, title: str, label: str
) -> tuple[Path | str | None, dict[str, Any] | None]:
    clean = raw.strip()
    if is_media_uuid(clean):
        return clean, None
    resolved, bad = resolve_image_path(raw, title=title, label=label)
    if bad is not None or resolved is None:
        return None, bad
    return Path(resolved), None


def _check_inputs(
    project: str, name: str, image: str, body_image: str | None
) -> tuple[dict[str, Any] | None, Path | str, Path | str | None]:
    none: tuple[Path | str, Path | str | None] = (Path(), None)
    if (bad := validate_project(project)) is not None:
        return bad, *none
    if not name.strip():
        return bad_param("Blank Name", "name must not be blank."), *none
    portrait, bad = _resolve_character_image(
        image, title="Invalid Image", label="image"
    )
    if bad is not None or portrait is None:
        return bad, *none
    if body_image is None:
        return None, portrait, None
    body, bad = _resolve_character_image(
        body_image, title="Invalid Body Image", label="body_image"
    )
    if bad is not None or body is None:
        return bad, *none
    return None, portrait, body


@server.tool(
    name="character_create",
    description=(
        "Create a character from portrait `image` and optional `body_image` "
        "(local path or same-project media_id UUID), with name, voice, and personality."
    ),
)
@guarded
async def character_create(
    project_id: str,
    name: str,
    image: str,
    body_image: str | None = None,
    voice: str | None = None,
    personality: str | None = None,
    profile: str = DEFAULT_PROFILE,
) -> dict[str, Any]:
    """从本地立绘文件创建 Flow 角色。"""
    refusal, portrait, body = _check_inputs(project_id, name, image, body_image)
    if refusal is not None:
        return refusal
    voice_name = canonical_voice(voice) if voice is not None else None
    if voice is not None and voice_name is None:
        return bad_param(
            "Unknown Voice",
            f"unknown voice: {voice!r}; call character_voices for valid names.",
        )
    log.info(
        "mcp.tool.character_create", project_id=project_id, body=body_image is not None
    )
    resolved = resolve_and_validate_profile(profile)
    if isinstance(resolved, dict):
        return resolved
    return await flow_service.create_character(
        project_id,
        name=name,
        portrait=portrait,
        body=body,
        voice=voice_name,
        personality=personality,
        profile=resolved,
    )
