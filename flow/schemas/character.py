"""Flow Character 领域模型（仅保留稳定 ID，不含签名 URL）。"""

from dataclasses import dataclass

__all__ = [
    "Character",
    "CreatedCharacter",
    "ProjectRead",
    "VOICES",
    "Voice",
    "canonical_voice",
    "voice_from_wire",
    "voice_to_wire",
]


@dataclass(frozen=True)
class Voice:
    """Flow 角色音色库中的 Gemini TTS 音色（``name`` 为首字母大写的规范 ID）。"""

    name: str
    description: str | None = None

    @property
    def sample_url(self) -> str:
        return f"https://gstatic.com/aitestkitchen/voices/samples/{self.name}.wav"


VOICES: tuple[Voice, ...] = (
    Voice("Achernar", "Female, soft, high pitch"),
    Voice("Achird", "Male, friendly, mid pitch"),
    Voice("Algenib", "Male, gravelly, low pitch"),
    Voice("Algieba", "Male, easy-going, mid-low pitch"),
    Voice("Alnilam", "Male, firm, mid-low pitch"),
    Voice("Aoede", "Female, breezy, mid pitch"),
    Voice("Autonoe", "Female, bright, mid pitch"),
    Voice("Callirrhoe", "Female, easy-going, mid pitch"),
    Voice("Charon", "Male, informative, lower pitch"),
    Voice("Despina", "Female, smooth, mid pitch"),
    Voice("Enceladus", "Male, breathy, lower pitch"),
    Voice("Erinome", "Female, clear, mid pitch"),
    Voice("Fenrir", "Male, excitable, younger pitch"),
    Voice("Gacrux", "Female, mature, mid pitch"),
    Voice("Iapetus", "Male, clear, mid-low pitch"),
    Voice("Kore", "Female, firm, mid pitch"),
    Voice("Laomedeia", "Female, upbeat, mid-high pitch"),
    Voice("Leda", "Female, youthful, mid-high pitch"),
    Voice("Orus", "Male, firm, mid-low pitch"),
    Voice("Puck", "Male, upbeat, mid pitch"),
    Voice("Pulcherrima", "Ungendered, forward, mid-high pitch"),
    Voice("Rasalgethi", "Male, informative, mid pitch"),
    Voice("Sadachbia", "Male, lively, low pitch"),
    Voice("Sadaltager", "Male, knowledgeable, mid pitch"),
    Voice("Schedar", "Male, even, mid-low pitch"),
    Voice("Sulafat", "Female, warm, mid pitch"),
    Voice("Umbriel", "Male, smooth, lower pitch"),
    Voice("Vindemiatrix", "Female, gentle, mid pitch"),
    Voice("Zephyr", "Female, bright, mid-high pitch"),
    Voice("Zubenelgenubi", "Male, casual, mid-low pitch"),
)

_VOICE_BY_WIRE: dict[str, str] = {v.name.lower(): v.name for v in VOICES}


def _strip_voice_prefix(raw: str) -> str:
    cleaned = raw.strip()
    if cleaned.lower().startswith("voices/"):
        cleaned = cleaned[7:]
    return cleaned


def canonical_voice(name: str) -> str | None:
    return _VOICE_BY_WIRE.get(_strip_voice_prefix(name).lower())


def voice_from_wire(wire_id: str) -> str:
    """将线上传回的音色 ID 规范化；未知 ID 原样保留。"""
    cleaned = _strip_voice_prefix(wire_id)
    return _VOICE_BY_WIRE.get(cleaned.lower(), cleaned)


def voice_to_wire(name: str) -> str:
    """将规范音色名转为线上传输的 wire ID（小写无前缀）。"""
    return _strip_voice_prefix(name).lower()


@dataclass(frozen=True)
class Character:
    """从 ``Zzl0ze`` 解析出的角色实体（仅含稳定 ID，不含签名 URL）。"""

    entity_id: str
    display_name: str
    project_id: str
    workflow_ids: tuple[str, ...]
    voice: str | None
    personality: str | None
    thumbnail_media_id: str | None


@dataclass(frozen=True)
class ProjectRead:
    """``Zzl0ze`` 解析出的项目角色与可用音色列表。"""

    characters: tuple[Character, ...]
    voices: tuple[Voice, ...]


@dataclass(frozen=True)
class CreatedCharacter:
    """创建完成的角色实体及其槽位对齐的 workflow/media ID（头像在前）。"""

    entity_id: str
    workflow_ids: tuple[str, ...]
    media_ids: tuple[str, ...]
