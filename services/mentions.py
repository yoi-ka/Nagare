import dataclasses
import hashlib
import re
from dataclasses import dataclass
from typing import Any, Literal, cast

from core import (
    ConfigurationError,
    FlowApiError,
    GFlowError,
    get_logger,
    get_settings,
)
from flow.client import FlowApiClient

log = get_logger("mentions")


@dataclass
class MentionToken:
    start_idx: int
    end_idx: int
    candidate_text: str


@dataclass
class IndexEntry:
    id: str
    name: str
    kind: str  # "entity" or "media"
    # 角色无参考图时无法作为 referenceEntity 挂载；未携带该字段的来源默认 True
    has_reference_images: bool = True


class AssetIndex:
    def __init__(
        self,
        entities: list[Any] | None = None,
        media_assets: list[Any] | None = None,
        *,
        characters_unavailable: bool = False,
    ) -> None:
        self.entries: list[IndexEntry] = []
        # 角色目录不可用时，允许图片路径按首词名字走选择器挂载
        self.characters_unavailable = characters_unavailable

        for e in entities or []:
            if hasattr(e, "entity_id") and hasattr(e, "display_name"):
                self.entries.append(
                    IndexEntry(
                        id=str(e.entity_id),
                        name=str(e.display_name),
                        kind="entity",
                        has_reference_images=bool(getattr(e, "workflow_ids", None)),
                    )
                )
            elif isinstance(e, dict):
                d = cast(dict[str, Any], e)
                entity_id = d.get("entityId")
                info = d.get("entityInfo")
                info_dict = cast(dict[str, Any], info) if isinstance(info, dict) else {}
                display_name = info_dict.get("displayName")
                if entity_id and display_name:
                    self.entries.append(
                        IndexEntry(
                            id=str(entity_id), name=str(display_name), kind="entity"
                        )
                    )

        for m in media_assets or []:
            if isinstance(m, dict):
                dm = cast(dict[str, Any], m)
                media_id = dm.get("media_id")
                display_name = dm.get("display_name")
                if media_id and display_name:
                    self.entries.append(
                        IndexEntry(
                            id=str(media_id), name=str(display_name), kind="media"
                        )
                    )

    @classmethod
    async def build_for_project(
        cls,
        client: FlowApiClient,
        project_id: str,
        *,
        characters_optional: bool = False,
    ) -> AssetIndex:
        """从角色与媒体目录构建 @mention 索引；characters_optional=True 时角色目录不可用不报错。"""
        entities: list[Any] = []
        characters_unavailable = False
        try:
            entities = list(await client.list_characters(project_id))
        except GFlowError as exc:
            if not characters_optional:
                raise FlowApiError(
                    detail="the character source is unavailable"
                ) from exc
            log.warning(
                "mention_character_source_unavailable", error=type(exc).__name__
            )
            characters_unavailable = True

        return cls(
            entities=entities,
            media_assets=[],
            characters_unavailable=characters_unavailable,
        )


@dataclass
class ResolvedMention:
    name: str
    kind: str
    id: str
    shadowed: str | None = None


@dataclass
class ResolvedMentions:
    mentions: list[ResolvedMention]
    de_tagged_prompt: str


# 匹配非 @@ 转义且前面非单词字符的 @mention
_MENTION_RE = re.compile(r"@@|(?<!\w)@([^.!?,;:\n@]*)")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def parse_mentions(text: str) -> list[MentionToken]:
    tokens: list[MentionToken] = []
    for m in _MENTION_RE.finditer(text):
        candidate = m.group(1)
        if candidate is None:  # matched an "@@" escape, not a mention
            continue
        tokens.append(
            MentionToken(start_idx=m.start(), end_idx=m.end(), candidate_text=candidate)
        )
    return tokens


def resolve_mentions(
    tokens: list[MentionToken],
    index: AssetIndex,
    *,
    path: str,
    model: str,
    prompt: str = "",
    existing_refs: list[str] | None = None,
    existing_names: list[str] | None = None,
) -> ResolvedMentions:
    resolved_list: list[ResolvedMention] = []
    replacements: list[tuple[int, int, str]] = []
    existing_set: set[str] = set(existing_refs or [])
    # Character NAMES the caller already passed (--reference-entity-name). `existing_refs`
    # holds ids only, so a by-name mention is de-duplicated against these instead.
    existing_name_set = {n.casefold() for n in existing_names or []}
    seen_mention_ids: set[str] = set()

    # Determine reference cap
    if path == "image":
        from flow.schemas import ImageModel, image_reference_cap_for

        try:
            model_enum = ImageModel.from_cli(model)
            cap = image_reference_cap_for(model_enum)
        except Exception:
            cap = 4
    else:
        from flow.schemas import VideoModel, video_reference_cap_for

        try:
            model_enum = VideoModel.from_cli(model)
            cap = video_reference_cap_for(model_enum) if model_enum is not None else 4
        except Exception:
            cap = 4

    for tok in tokens:
        cand = tok.candidate_text

        if cand.lower().startswith("me") and (
            len(cand) == 2 or not re.match(r"\w", cand[2], re.UNICODE)
        ):
            log.info("mention_unresolved", name="me")
            raise ConfigurationError(
                detail="Avatar likeness (@me) is not supported.",
                remediation_hint="Remove @me or mention a character instead.",
            )

        # Greedily match longest name in the index
        matches: list[IndexEntry] = []
        for entry in index.entries:
            name_len = len(entry.name)
            if cand.lower().startswith(entry.name.lower()):
                # Word boundary check
                if len(cand) == name_len or not re.match(
                    r"\w", cand[name_len], re.UNICODE
                ):
                    matches.append(entry)

        matched_entry: IndexEntry | None = None
        shadowed_id: str | None = None

        if matches:
            # Sort by length descending, so longest match is first
            matches.sort(key=lambda m: len(m.name), reverse=True)
            max_len = len(matches[0].name)
            best_matches: list[IndexEntry] = [
                m for m in matches if len(m.name) == max_len
            ]

            entities_matched: list[IndexEntry] = [
                m for m in best_matches if m.kind == "entity"
            ]
            media_matched: list[IndexEntry] = [
                m for m in best_matches if m.kind == "media"
            ]

            if entities_matched:
                if len(entities_matched) > 1:
                    log.info("mention_unresolved", name=entities_matched[0].name)
                    ids_str = ", ".join(ent.id for ent in entities_matched)
                    raise ConfigurationError(
                        detail=(
                            f"Ambiguous mention of '{entities_matched[0].name}': "
                            f"multiple entity assets found with ids: {ids_str}"
                        )
                    )
                matched_entry = entities_matched[0]
                if media_matched:
                    shadowed_id = media_matched[0].id
            else:
                if len(media_matched) > 1:
                    log.info("mention_unresolved", name=media_matched[0].name)
                    ids_str = ", ".join(ent.id for ent in media_matched)
                    raise ConfigurationError(
                        detail=(
                            f"Ambiguous mention of '{media_matched[0].name}': "
                            f"multiple media assets found with ids: {ids_str}"
                        )
                    )
                matched_entry = media_matched[0]

        if matched_entry is None and index.characters_unavailable and path == "image":
            # 无角色目录时取首个空白分隔词作为角色名
            words = cand.split(maxsplit=1)
            if words:
                name = words[0]
                log.info(
                    "mention_resolved_by_name", kind="entity", name_chars=len(name)
                )
                key = name.casefold()
                if key not in seen_mention_ids and key not in existing_name_set:
                    seen_mention_ids.add(key)
                    resolved_list.append(
                        ResolvedMention(name=name, kind="entity", id="")
                    )
                replacements.append(
                    (tok.start_idx, tok.start_idx + 1 + len(name), name)
                )
                continue

        if matched_entry is None:
            m = re.match(r"^(\w[\w-]*)", cand, re.UNICODE)
            unknown_name = m.group(1) if m else cand
            available_names = sorted(
                {_ANSI_RE.sub("", ent.name) for ent in index.entries}
            )
            available_str = ", ".join(available_names) if available_names else "<none>"

            log.info("mention_unresolved", name=unknown_name)
            raise ConfigurationError(
                detail=f"Unknown mention '@{unknown_name}'. Available assets: {available_str}"
            )

        if matched_entry.kind == "media" and path == "video":
            log.info("mention_unresolved", name=matched_entry.name)
            raise ConfigurationError(
                detail=f"Media mentions are not supported for video ('@{matched_entry.name}')."
            )

        if not re.match(r"^[a-zA-Z0-9_-]+$", matched_entry.id):
            log.info("mention_unresolved", name=matched_entry.name)
            raise ConfigurationError(
                detail=(
                    f"Invalid asset ID format resolved for mention "
                    f"'@{matched_entry.name}': {matched_entry.id}"
                )
            )

        if matched_entry.kind == "entity" and not matched_entry.has_reference_images:
            log.info("mention_unresolved", name=matched_entry.name)
            raise ConfigurationError(
                detail=f"@{matched_entry.name} has no reference images.",
                remediation_hint=(
                    "Create the character with a portrait via character(action='create') first."
                ),
            )

        settings = get_settings()
        is_redacted = settings.history_prompts == "redacted"
        resolved_name = matched_entry.name
        if is_redacted:
            resolved_name = hashlib.sha256(resolved_name.encode("utf-8")).hexdigest()

        log.info(
            "mention_resolved",
            name=resolved_name,
            kind=matched_entry.kind,
            id=matched_entry.id,
            shadowed=shadowed_id,
        )

        if matched_entry.id not in seen_mention_ids:
            seen_mention_ids.add(matched_entry.id)
            if matched_entry.id not in existing_set:
                resolved_list.append(
                    ResolvedMention(
                        name=resolved_name,
                        kind=matched_entry.kind,
                        id=matched_entry.id,
                        shadowed=shadowed_id,
                    )
                )

        matched_len = len(matched_entry.name)
        replacements.append(
            (tok.start_idx, tok.start_idx + 1 + matched_len, matched_entry.name)
        )

    total_refs = len(existing_set | seen_mention_ids)
    if total_refs > cap:
        raise ConfigurationError(
            detail=f"reference cap of {cap} exceeded for model '{model}' (requested {total_refs})"
        )

    replacements.sort(key=lambda r: r[0], reverse=True)
    current_prompt = prompt
    for start, end, name in replacements:
        current_prompt = current_prompt[:start] + name + current_prompt[end:]
    current_prompt = current_prompt.replace("@@", "@")

    return ResolvedMentions(mentions=resolved_list, de_tagged_prompt=current_prompt)


def _model_str(model: object) -> str:
    if model is None:
        return ""
    value = cast("Any", model)
    return str(value.value) if hasattr(model, "value") else str(model)


async def resolve_and_apply[ReqT](
    client: FlowApiClient,
    req: ReqT,
    *,
    path: Literal["image", "video"],
    project_id: str | None,
) -> ReqT:
    """解析 req.prompt 中的 @mention 并回填引用字段。"""
    r: Any = req

    tokens = parse_mentions(r.prompt)
    if tokens:
        if not project_id:
            raise ConfigurationError(
                detail="Mentions require project_id.",
                remediation_hint="Pass project_id to specify the project scope.",
            )

        is_image = path == "image"
        index = await AssetIndex.build_for_project(
            client, project_id, characters_optional=is_image
        )

        existing_refs = list(r.reference_entities)
        current_refs: list[Any] = list(r.refs) if is_image else []
        if is_image:
            existing_refs += [ref.name for ref in current_refs]

        resolved = resolve_mentions(
            tokens,
            index,
            path=path,
            model=_model_str(r.model),
            prompt=r.prompt,
            existing_refs=existing_refs,
            existing_names=list(r.reference_entity_names),
        )

        new_entities = list(r.reference_entities)
        new_entity_names = list(r.reference_entity_names)
        for m in resolved.mentions:
            if m.kind == "entity":
                if m.id:
                    new_entities.append(m.id)
                new_entity_names.append(m.name)
            elif m.kind == "media" and is_image:
                from flow.schemas import ImageRef

                current_refs.append(ImageRef(name=m.id, display_name=m.name))

        changes: dict[str, Any] = {
            "prompt": resolved.de_tagged_prompt,
            "reference_entities": tuple(new_entities),
            "reference_entity_names": tuple(new_entity_names),
        }
        if is_image:
            changes["refs"] = tuple(current_refs)
        r = dataclasses.replace(r, **changes)

    return cast("ReqT", r)
