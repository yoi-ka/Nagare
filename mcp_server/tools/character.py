"""MCP tool for Flow Character entities."""

from pathlib import Path
from typing import Any, Literal

from core import UUID_RE
from flow.schemas import canonical_voice
from services import effective_project_ref, flow_service

from .._texts import TOOL_DESCRIPTIONS
from ..server import server
from ._common import (
    DEFAULT_PROFILE,
    ExistingProjectParam,
    bad_param,
    guarded,
    log,
    resolve_and_validate_profile,
    resolve_image_path,
    validate_project,
)


def _resolve_character_image(
    raw: str, *, title: str, label: str
) -> tuple[Path | str | None, dict[str, Any] | None]:
    clean = raw.strip()
    if UUID_RE.fullmatch(clean):
        return clean, None
    resolved, bad = resolve_image_path(raw, title=title, label=label)
    if bad is not None or resolved is None:
        return None, bad
    return Path(resolved), None


def _check_inputs(
    name: str, image: str, body_image: str | None
) -> tuple[dict[str, Any] | None, Path | str, Path | str | None]:
    none: tuple[Path | str, Path | str | None] = (Path(), None)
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
    name="character",
    description=TOOL_DESCRIPTIONS["character"],
)
@guarded
async def character(
    action: Literal["list", "voices", "show", "create"] = "list",
    project: ExistingProjectParam = None,
    entity_id: str | None = None,
    name: str | None = None,
    image: str | None = None,
    body_image: str | None = None,
    voice: str | None = None,
    personality: str | None = None,
    profile: str = DEFAULT_PROFILE,
) -> dict[str, Any]:
    """统一管理 Flow 角色（列表、音色、详情、创建）。"""
    if (bad := validate_project(project)) is not None:
        return bad

    if action == "voices":
        if project is None:
            return await flow_service.list_voices()
        resolved = resolve_and_validate_profile(profile)
        if isinstance(resolved, dict):
            return resolved
        return await flow_service.list_voices(project, profile=resolved)

    resolved = resolve_and_validate_profile(profile)
    if isinstance(resolved, dict):
        return resolved
    if not effective_project_ref(project, resolved):
        return bad_param(
            "Project Required", f"action={action!r} requires 'project'."
        )

    if action == "list":
        log.info("mcp.tool.character", action="list", project=project, profile=resolved)
        return await flow_service.list_characters(project, profile=resolved)

    if action == "show":
        if (entity_id is None) == (name is None):
            return bad_param(
                "Ambiguous Character Selector",
                "Provide exactly one of 'entity_id' or 'name'.",
            )
        log.info(
            "mcp.tool.character",
            action="show",
            project=project,
            by="id" if entity_id else "name",
        )
        return await flow_service.get_character(
            project, entity_id=entity_id, name=name, profile=resolved
        )

    if not name or not name.strip():
        return bad_param("Blank Name", "action='create' requires a non-blank 'name'.")
    if not image:
        return bad_param("Image Required", "action='create' requires 'image'.")
    refusal, portrait, body = _check_inputs(name, image, body_image)
    if refusal is not None:
        return refusal
    voice_name = canonical_voice(voice) if voice is not None else None
    if voice is not None and voice_name is None:
        return bad_param(
            "Unknown Voice",
            f"unknown voice: {voice!r}; call character(action='voices') for valid names.",
        )
    log.info(
        "mcp.tool.character",
        action="create",
        project=project,
        body=body_image is not None,
    )
    return await flow_service.create_character(
        project,
        name=name,
        portrait=portrait,
        body=body,
        voice=voice_name,
        personality=personality,
        profile=resolved,
    )
