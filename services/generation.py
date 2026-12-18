import re

from core import ConfigurationError, Settings, get_settings
from flow.http import BrowserVisibility, plan_visibility

FLOW_ID_RE = re.compile(r"^[A-Za-z0-9\-]{1,128}$")


def slugify_project_name(prompt: str | None, prefix: str = "nagare") -> str:
    """从 prompt 生成安全的项目标题 slug。"""
    if not prompt or not prompt.strip():
        return f"{prefix}-project"

    text = re.sub(r"[^a-z0-9\s-]", "", prompt.lower())
    slug = re.sub(r"[\s-]+", "-", text).strip("-")
    if not slug:
        return f"{prefix}-project"

    slug = slug[:40].rstrip("-")
    return slug or f"{prefix}-project"


def default_project(
    project_id: str | None, project_name: str | None, profile: str
) -> str | None:
    """解析默认项目：显式传入优先，否则按 profile 读取配置。"""
    if project_id is not None or project_name is not None:
        return project_id
    return get_settings().project_for(profile)


def resolve_extend_project(
    *,
    project_id: str | None,
    project_name: str | None,
    profile_name: str,
    media_id: str | None,
    command: str = "extend",
) -> str | None:
    """解析 video extend/edit 的目标项目。"""
    resolved = default_project(project_id, project_name, profile_name)
    if resolved is None and media_id is not None:
        raise ConfigurationError(
            f"project_id is required: {command} needs the owning project for this clip."
        )
    return resolved


def client_visibility(settings: Settings) -> BrowserVisibility:
    return plan_visibility(settings.browser_visibility)
