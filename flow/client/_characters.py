"""Character surface: character entities and voices over direct batchexecute RPC."""

from pathlib import Path
from typing import cast

from core import ConfigurationError, get_logger, validate_image_file

from ..http import DirectHttpTransport, read_project_direct
from ..schemas import Character, CreatedCharacter, ProjectRead, Voice
from ._media_edit import MediaEditSurface

logger = get_logger(__name__)


class CharacterSurface(MediaEditSurface):
    async def _read_project(self, project_id: str) -> ProjectRead:
        page = await self._checkout_page()
        try:
            return await read_project_direct(page, project_id)
        finally:
            self._checkin_page(page)

    async def list_characters(self, project_id: str) -> list[Character]:
        chars = list((await self._read_project(project_id)).characters)
        logger.debug("character.list_fetched", project_id=project_id, count=len(chars))
        return chars

    async def list_voices(self, project_id: str) -> list[Voice]:
        voices = list((await self._read_project(project_id)).voices)
        logger.debug(
            "character.voices_fetched", project_id=project_id, count=len(voices)
        )
        return voices

    async def get_character(
        self,
        project_id: str,
        *,
        entity_id: str | None = None,
        name: str | None = None,
    ) -> Character:
        """Fetch a single :class:`Character` by exact ``entity_id`` or ``name``."""
        if entity_id is None and name is None:
            msg = "Provide either entity_id or name"
            raise ValueError(msg)
        chars = await self.list_characters(project_id)
        if entity_id is not None:
            match = [c for c in chars if c.entity_id == entity_id]
        else:
            match = [c for c in chars if c.display_name == name]
        if not match:
            lookup = entity_id if entity_id is not None else repr(name)
            raise ConfigurationError(
                detail=f"character not found: {lookup}",
                route="batchexecute:Zzl0ze",
                remediation_hint="Call character_list to see available characters.",
            )
        if len(match) > 1:
            ids = ", ".join(c.entity_id for c in match)
            raise ConfigurationError(
                detail=f"ambiguous character name {name!r} matches multiple entities: {ids}",
                route="batchexecute:Zzl0ze",
                remediation_hint="Pass entity_id to select one character unambiguously.",
            )
        return match[0]

    async def create_character_from_files(
        self,
        project_id: str,
        *,
        name: str,
        portrait: Path | str,
        body: Path | str | None = None,
        voice: str | None = None,
        personality: str | None = None,
    ) -> CreatedCharacter:
        """Create a character from local files or media_ids (C4BZMd/maseQ/rzMKMb)."""
        for item in (portrait, body):
            if not isinstance(item, Path):
                continue
            try:
                await validate_image_file(item)
            except (OSError, ValueError) as exc:
                raise ConfigurationError(
                    detail=f"cannot use {item.name} as a character image: {exc}"
                ) from exc
        transport = cast("DirectHttpTransport", self.transport)
        return await transport.create_character_direct(
            project_id=project_id,
            name=name,
            portrait=portrait,
            body=body,
            voice=voice,
            personality=personality,
        )
