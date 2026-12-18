"""Pure protocol builders and parsers for Flow character RPCs (Zzl0ze/C4BZMd/rzMKMb/maseQ)."""

from typing import Any, cast

from core import WireFormatError

from ..schemas import (
    Character,
    CreatedCharacter,  # noqa: F401
    ProjectRead,
    Voice,
    voice_from_wire,
    voice_to_wire,
)
from .batchexecute import discovery_head

PROJECT_READ_RPC = "Zzl0ze"
CREATE_CHARACTER_RPC = "C4BZMd"
UPDATE_CHARACTER_RPC = "rzMKMb"
UPLOAD_IMAGE_RPC = "maseQ"

PORTRAIT_SLOT = 0
BODY_SLOT = 1

_CHARACTERS_SLOT = 5
_VOICES_SLOT = 3


def _drift(
    payload: object, what: str, rpcid: str = PROJECT_READ_RPC
) -> WireFormatError:
    return WireFormatError(
        detail=f"batchexecute {rpcid}: {what}",
        route=f"batchexecute:{rpcid}",
        discovery={"rpcid": rpcid, "payload_head": discovery_head(payload)},
    )


def _list(node: object) -> list[Any] | None:
    return cast("list[Any]", node) if isinstance(node, list) else None


def _str(node: object) -> str | None:
    return node if isinstance(node, str) and node else None


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _trim_trailing_none(items: list[Any]) -> list[Any]:
    while items and items[-1] is None:
        items.pop()
    return items


def build_project_read_payload(project_id: str) -> list[Any]:
    """构建 ``Zzl0ze`` 读取项目角色与音色列表的请求载荷。"""
    return [f"projects/{project_id}"]


def build_create_character_payload(
    project_id: str, *, display_name: str | None = None
) -> list[Any]:
    """构建 ``C4BZMd`` 创建角色实体的请求载荷。"""
    return [[project_id, None, None, [1, display_name, []]]]


def build_update_character_payload(
    project_id: str,
    entity_id: str,
    *,
    name: str | None = None,
    personality: str | None = None,
    voice: str | None = None,
) -> list[Any]:
    """构建 ``rzMKMb`` 更新角色名称、性格与音色的请求载荷。"""
    paths: list[str] = []
    if name is not None:
        paths.append("entity_info.display_name")
    if personality is not None:
        paths.append("entity_info.character_info.personality_notes")
        personality = _lf(personality)
    if voice is not None:
        paths.append("entity_info.character_info.audio_references")
    if not paths:
        msg = "At least one character field must be provided"
        raise ValueError(msg)

    char_info: list[Any] | None = None
    if voice is not None or personality is not None:
        audio_refs = [[None, voice_to_wire(voice)]] if voice is not None else None
        char_info = _trim_trailing_none([None, audio_refs, personality])

    entity_info = _trim_trailing_none([None, name, char_info])
    entity = [project_id, entity_id, None, entity_info]
    return [entity, [paths]]


def _character_row_header(
    cells: list[Any], payload: object, rpcid: str = PROJECT_READ_RPC
) -> tuple[str, str, list[Any]]:
    info = _list(cells[3]) if len(cells) > 3 else None
    project = _str(cells[0]) if cells else None
    entity = _str(cells[1]) if len(cells) > 1 else None
    if (
        info is None
        or project is None
        or entity is None
        or len(info) < 2
        or type(info[0]) is not int
    ):
        raise _drift(
            payload,
            "a character row has no [project, entity, _, [kind, name, …]]",
            rpcid,
        )
    return project, entity, info


def _workflow_ids(
    parts: list[Any], payload: object, rpcid: str = PROJECT_READ_RPC
) -> tuple[str, ...]:
    images_cell = parts[0] if parts else None
    images = _list(images_cell)
    if images_cell is not None and images is None:
        raise _drift(payload, "character images are not [[workflow_id, …], …]", rpcid)
    ids: list[str] = []
    for ref in images or []:
        cells = _list(ref)
        if cells is None:
            raise _drift(
                payload, "a character image ref is not [workflow_id, …]", rpcid
            )
        if cells and (wf := _str(cells[0])) is not None:
            ids.append(wf)
    return tuple(ids)


def _character_voice(
    parts: list[Any], payload: object, rpcid: str = PROJECT_READ_RPC
) -> str | None:
    voice_cell = parts[1] if len(parts) > 1 else None
    voice_refs = _list(voice_cell)
    if voice_cell is not None and voice_refs is None:
        raise _drift(payload, "character voice refs are not [[_, wire_id], …]", rpcid)
    voice_id: str | None = None
    if voice_refs:
        first_ref = _list(voice_refs[0])
        if first_ref is None or len(first_ref) < 2:
            raise _drift(payload, "character voice ref has no [_, wire_id]", rpcid)
        voice_id = _str(first_ref[1]) or _str(first_ref[0])
    return voice_from_wire(voice_id) if voice_id else None


def _character_parts(
    info: list[Any], payload: object, rpcid: str = PROJECT_READ_RPC
) -> list[Any]:
    raw = info[2] if len(info) > 2 else None
    if raw is None:
        return []
    parts = _list(raw)
    if parts is None:
        raise _drift(payload, "character parts (info[2]) is not a list", rpcid)
    return parts


def _parse_character_row(
    row: object,
    payload: object,
    rpcid: str = PROJECT_READ_RPC,
    *,
    skip_archived: bool = True,
) -> Character | None:
    cells = _list(row) or []
    project, entity, info = _character_row_header(cells, payload, rpcid)
    if info[0] != 1:
        return None
    if skip_archived and len(info) > 4 and info[4] in (True, 1):
        return None
    parts = _character_parts(info, payload, rpcid)
    workflow_ids = _workflow_ids(parts, payload, rpcid)
    voice = _character_voice(parts, payload, rpcid)
    personality = _str(parts[2]) if len(parts) > 2 else None
    return Character(
        entity_id=entity,
        display_name=_str(info[1]) or "",
        project_id=project,
        workflow_ids=workflow_ids,
        voice=voice,
        personality=personality,
        thumbnail_media_id=_str(cells[4]) if len(cells) > 4 else None,
    )


def _parse_voice(entry: object) -> Voice | None:
    cells = _list(entry) or []
    name = _str(cells[2]) if len(cells) > 2 else None
    if name is None:
        return None
    detail = _list(cells[3]) if len(cells) > 3 else None
    labels = _list(detail[10]) if detail and len(detail) > 10 else None
    first = _list(labels[0]) if labels else None
    return Voice(name, _str(first[1]) if first and len(first) > 1 else None)


def parse_project_read(
    payload: object, *, project_id: str | None = None
) -> ProjectRead:
    """解析 ``Zzl0ze`` 响应为角色列表与可用音色列表；结构异常时抛出 WireFormatError。"""
    top = _list(payload)
    if top is None:
        raise _drift(payload, "the reply is not a list")
    rows = top[_CHARACTERS_SLOT] if len(top) > _CHARACTERS_SLOT else None
    if rows is not None and _list(rows) is None:
        raise _drift(payload, "slot 5 (characters) is not a list")
    characters = tuple(
        char
        for row in _list(rows) or []
        if (char := _parse_character_row(row, payload)) is not None
        and (project_id is None or char.project_id == project_id)
    )
    voices_raw = top[_VOICES_SLOT] if len(top) > _VOICES_SLOT else None
    voices = tuple(
        v for e in _list(voices_raw) or [] if (v := _parse_voice(e)) is not None
    )
    return ProjectRead(characters=characters, voices=voices)


def parse_created_character(payload: object, *, project_id: str) -> Character:
    """解析 ``C4BZMd`` 响应并返回新建的 ``Character`` 实体。"""
    rows = _list(payload)
    if not rows:
        raise _drift(
            payload, "the reply carries no created entity", CREATE_CHARACTER_RPC
        )
    char = _parse_character_row(
        rows[0], payload, CREATE_CHARACTER_RPC, skip_archived=False
    )
    if char is None or char.project_id != project_id:
        raise _drift(
            payload,
            f"the reply names no new character in {project_id}",
            CREATE_CHARACTER_RPC,
        )
    return char


def parse_bound_upload(payload: object, *, entity_id: str) -> tuple[str, str]:
    """解析绑定到角色的 ``maseQ`` 响应，返回 ``(workflow_id, media_id)``。"""
    rows = _list(payload) or []
    media = _list(rows[0]) if rows else None
    workflow = _list(rows[1]) if len(rows) > 1 else None
    media_id = _str(media[0]) if media else None
    workflow_id = _str(workflow[0]) if workflow else None
    bound = _str(workflow[5]) if workflow and len(workflow) > 5 else None
    if media_id is None or workflow_id is None:
        raise _drift(payload, "the reply names no media and workflow", UPLOAD_IMAGE_RPC)
    if bound != entity_id:
        raise _drift(
            payload,
            f"the upload was not bound to {entity_id} (bound to {bound})",
            UPLOAD_IMAGE_RPC,
        )
    return workflow_id, media_id


def _same_field(field: str, got: str | None, want: str) -> bool:
    if field == "voice":
        return (got or "").casefold() == voice_from_wire(want).casefold()
    if field == "personality":
        return _lf(got or "") == _lf(want)
    return got == want


def verify_character_patch(
    payload: object,
    *,
    entity_id: str,
    name: str | None = None,
    voice: str | None = None,
    personality: str | None = None,
) -> Character:
    """校验 ``rzMKMb`` 回显的字段是否与请求一致。"""
    rows = _list(payload)
    char = (
        _parse_character_row(rows[0], payload, UPDATE_CHARACTER_RPC) if rows else None
    )
    if char is None:
        raise _drift(payload, "the reply carries no character", UPDATE_CHARACTER_RPC)
    asked = {"name": name, "voice": voice, "personality": personality}
    got = {
        "name": char.display_name,
        "voice": char.voice,
        "personality": char.personality,
    }
    wrong = [
        f"{field} is {got[field]!r}, not {want!r}"
        for field, want in asked.items()
        if want is not None and not _same_field(field, got[field], want)
    ]
    if char.entity_id != entity_id:
        wrong.insert(0, f"it names entity {char.entity_id}, not {entity_id}")
    if wrong:
        raise _drift(
            payload,
            "the write was not applied: " + "; ".join(wrong),
            UPDATE_CHARACTER_RPC,
        )
    return char
