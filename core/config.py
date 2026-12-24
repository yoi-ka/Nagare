import json
import os
import re
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal, cast
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)
from pydantic_settings import (
    BaseSettings,
    NoDecode,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from . import paths

CONFIG_FILENAME = "config.json"


def _truthy(value: object) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "t", "yes", "y", "on")
    return bool(value)


DEFAULT_PORT = 2050

DISABLEABLE_TOOL_GROUPS: tuple[str, ...] = (
    "image",
    "video",
    "music",
    "character",
    "media",
)


class LogLevel(StrEnum):
    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"


class LogFormat(StrEnum):
    AUTO = "auto"
    TEXT = "text"
    JSON = "json"


class BrowserEngine(StrEnum):
    PLAYWRIGHT = "playwright"
    PATCHRIGHT = "patchright"


def _validate_project_id(v: object) -> str | None:
    if isinstance(v, str):
        v = v.strip()
    if v is None or v == "":
        return None
    if not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9\-]{1,128}", v):
        msg = "project must be a Flow project id: 1-128 letters, digits, or hyphens"
        raise ValueError(msg)
    return v


def _validate_proxy_url(v: object) -> str | None:
    if v is None or v == "":
        return None
    if not isinstance(v, str):
        msg = "invalid proxy: not a string"
        raise ValueError(msg)
    url = urlsplit(v.strip())
    try:
        port = url.port
    except ValueError:
        port = -1
    problem = None
    if url.scheme not in ("http", "https", "socks5"):
        problem = "scheme must be http://, https:// or socks5://"
    elif "@" in url.netloc:
        problem = "proxy credentials (user:pass@) are not supported"
    elif (
        not url.hostname
        or port in (None, -1)
        or url.path not in ("", "/")
        or url.query
    ):
        problem = "expected scheme://host:port with nothing after the port"
    if problem:
        msg = f"invalid proxy: {problem}"
        raise ValueError(msg)
    return v.strip()


class ProfileConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    project: str | None = None
    max_credits: int | None = Field(default=None, ge=0)
    proxy: str | None = None

    @field_validator("project", mode="before")
    @classmethod
    def _check_project(cls, v: object) -> str | None:
        return _validate_project_id(v)

    @field_validator("proxy", mode="before")
    @classmethod
    def _check_proxy(cls, v: object) -> str | None:
        return _validate_proxy_url(v)


class _NagareJsonConfigSource(PydanticBaseSettingsSource):
    """从 NAGARE_HOME/config.json 读取配置并展开 default_profile / browser 分组。"""

    def __init__(self, settings_cls: type[BaseSettings]) -> None:
        super().__init__(settings_cls)
        self._data: dict[str, Any] | None = None

    def _load(self) -> dict[str, Any]:
        if self._data is not None:
            return self._data
        env_home = os.environ.get("NAGARE_HOME", "").strip()
        home = Path(env_home).expanduser() if env_home else paths.default_home()
        cfg_path = home / CONFIG_FILENAME
        if not cfg_path.exists():
            self._data = {}
            return self._data
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            msg = f"Failed to load {cfg_path}: {exc}"
            raise ValueError(msg) from exc
        if not isinstance(raw, dict):
            msg = f"Invalid {cfg_path}: top-level JSON value must be an object."
            raise ValueError(msg)

        flat: dict[str, Any] = {}
        for k, v in raw.items():
            if k == "default_profile":
                flat.setdefault("profile", v)
            elif k == "browser":
                if not isinstance(v, dict):
                    msg = f"Invalid {cfg_path}: 'browser' must be an object."
                    raise ValueError(msg)
                for bk, bv in v.items():
                    flat.setdefault(f"browser_{bk}", bv)
            else:
                flat[k] = v
        self._data = flat
        return self._data

    def get_field_value(self, field: Any, field_name: str) -> tuple[Any, str, bool]:
        data = self._load()
        if field_name in data:
            return data[field_name], field_name, False
        return None, field_name, False

    def __call__(self) -> dict[str, Any]:
        return dict(self._load())


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="NAGARE_",
        case_sensitive=False,
        extra="ignore",
        hide_input_in_errors=True,
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        del dotenv_settings
        return (
            init_settings,
            env_settings,
            _NagareJsonConfigSource(settings_cls),
            file_secret_settings,
        )

    home: Path = Field(default_factory=paths.default_home)
    output_dir: Path = Field(default_factory=paths.default_output_dir)
    max_credits: int | None = Field(default=None, ge=0)
    disabled_tool_groups: Annotated[tuple[str, ...], NoDecode] = ()
    history_prompts: Literal["store", "redacted"] = "store"
    profile: str | None = None
    auth_login_timeout: int = Field(default=600, ge=1, le=86400)
    concurrency: int = Field(default=1, ge=1, le=16)
    lease_wait_seconds: float = Field(default=0.0, ge=0.0, le=3600.0)
    browser_visibility: Literal["auto", "headless", "headed"] = "auto"
    headless: bool = False
    browser_window_position: str = Field(
        default="-30000,-30000", pattern=r"^(-?\d+,-?\d+)?$"
    )
    browser_proxy: str | None = None
    browser_cdp_url: str | None = None
    browser_channel: str | None = "chrome"
    project: str | None = None
    profiles: dict[str, ProfileConfig] = Field(default_factory=dict)
    browser_engine: BrowserEngine = BrowserEngine.PLAYWRIGHT
    har_path: Path | None = None
    debug_traceback: bool = False
    log_level: LogLevel = LogLevel.INFO
    log_format: LogFormat = LogFormat.TEXT
    daemon_token: SecretStr | None = None
    port: int = Field(default=DEFAULT_PORT, ge=1, le=65535)

    @field_validator("disabled_tool_groups", mode="before")
    @classmethod
    def _validate_disabled_tool_groups(cls, v: object) -> tuple[str, ...]:
        if v is None:
            return ()
        items: list[object]
        if isinstance(v, str):
            text = v.strip()
            if not text:
                return ()
            if text.startswith("["):
                parsed = json.loads(text)
                if not isinstance(parsed, list):
                    raise ValueError(
                        "disabled_tool_groups JSON value must be a list of names"
                    )
                items = parsed
            else:
                items = [part for part in text.split(",") if part.strip()]
        elif isinstance(v, (list, tuple, set)):
            items = list(v)
        else:
            raise ValueError(
                "disabled_tool_groups must be a list or comma-separated string"
            )

        out: list[str] = []
        seen: set[str] = set()
        for raw in items:
            if not isinstance(raw, str):
                raise ValueError(f"Invalid tool group name: {raw!r}")
            name = raw.strip().lower()
            if not name:
                continue
            if name not in DISABLEABLE_TOOL_GROUPS:
                raise ValueError(
                    f"Unknown or non-disableable tool group {raw!r}; choose from {list(DISABLEABLE_TOOL_GROUPS)}"
                )
            if name not in seen:
                seen.add(name)
                out.append(name)
        return tuple(out)

    @field_validator("home", mode="before")
    @classmethod
    def _empty_home_means_unset(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return paths.default_home()
        return value

    @field_validator("browser_cdp_url", "browser_channel", mode="before")
    @classmethod
    def _validate_empty_to_none(cls, v: object) -> object:
        if isinstance(v, str):
            v = v.strip()
            if v == "" or v.lower() in ("none", "off", "false"):
                return None
        return v

    @field_validator("project", mode="before")
    @classmethod
    def _validate_project(cls, v: object) -> str | None:
        return _validate_project_id(v)

    @field_validator("browser_proxy", mode="before")
    @classmethod
    def _validate_browser_proxy(cls, v: object) -> str | None:
        return _validate_proxy_url(v)

    @model_validator(mode="before")
    @classmethod
    def _resolve_browser_visibility_alias(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        raw = dict(cast("dict[str, object]", data))
        if "browser_visibility" not in raw and "headless" in raw:
            raw["browser_visibility"] = (
                "headless" if _truthy(raw["headless"]) else "auto"
            )
        if "browser_visibility" in raw:
            raw["headless"] = raw["browser_visibility"] == "headless"
        return raw

    @field_validator("home", "output_dir", "har_path", mode="after")
    @classmethod
    def _expand_user_path(cls, value: Path | None) -> Path | None:
        return value.expanduser() if value is not None else None

    def profile_subdir(self, name: str) -> Path:
        return self.home / f"profile_{name}"

    def project_for(self, profile: str | None) -> str | None:
        if os.environ.get("NAGARE_PROJECT", "").strip():
            return self.project
        if profile and (cfg := self.profiles.get(profile)) and cfg.project is not None:
            return cfg.project
        return self.project

    def max_credits_for(self, profile: str | None) -> int | None:
        if os.environ.get("NAGARE_MAX_CREDITS", "").strip():
            return self.max_credits
        if (
            profile
            and (cfg := self.profiles.get(profile))
            and cfg.max_credits is not None
        ):
            return cfg.max_credits
        return self.max_credits

    def proxy_for(self, profile: str | None) -> str | None:
        if os.environ.get("NAGARE_BROWSER_PROXY", "").strip():
            return self.browser_proxy
        if profile and (cfg := self.profiles.get(profile)) and cfg.proxy is not None:
            return cfg.proxy
        return self.browser_proxy


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def reset_settings() -> None:
    get_settings.cache_clear()
