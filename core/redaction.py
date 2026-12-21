"""敏感凭据、签名 URL 与账号邮箱脱敏工具。"""

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Literal, cast

PromptMode = Literal["store", "redacted"]
SENSITIVE_URL_KEYS = {"fifeurl", "fife_url", "signedurl", "downloadurl", "mediaurl"}
SENSITIVE_QUERY_KEYS = (
    "signature=",
    "x-goog-signature=",
    "x-goog-credential=",
    "expires=",
)
_REDACTED_URL = "<redacted:url>"
_REDACTED_TOKEN = "<redacted:token>"  # noqa: S105

# 自由文本敏感模式（均限定边界长度，防止长串回溯）
_SECRET_TEXT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # URL 内嵌账密（优先于邮箱规则）
    (
        re.compile(r"\b([a-z][a-z0-9+.-]{0,31}://)[^\s/@:]+:[^\s/]*@", re.IGNORECASE),
        r"\1<redacted:secret>@",
    ),
    # lh*.googleusercontent.com/asb/ 能力链接（无 Signature= 参数）
    (
        re.compile(
            r"https?://lh\d\.googleusercontent\.com/asb/[^\s\"'\\,\]]+", re.IGNORECASE
        ),
        _REDACTED_URL,
    ),
    # batchexecute XSRF token（token:13位毫秒时间戳）
    (
        re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{20,64}(?::|%3[Aa])\d{13}(?!\d)"),
        _REDACTED_TOKEN,
    ),
    (re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE), "<redacted:secret>"),
    (re.compile(r"SAPISIDHASH\s+\S+", re.IGNORECASE), "<redacted:secret>"),
    # Google 认证 Cookie 键值对
    (
        re.compile(
            r"(?<![\w.])(?:__Secure-(?:next-auth\.session-token|[13]PSID[A-Z]*|[13]PAPISID)"
            r"|SAPISIDHASH|SAPISID|APISID|SSID|HSID|OSID|LSID|SIDCC|SID|NID|AEC)"
            r"\s*=\s*\S+",
            re.IGNORECASE,
        ),
        "<redacted:secret>",
    ),
    # Supabase Auth Cookie 键值对（Flow Music）
    (
        re.compile(r"sb-sb-auth-token(?:\.\d+)?\s*=\s*\S+", re.IGNORECASE),
        "<redacted:secret>",
    ),
    # batchexecute 表单/查询字段 at / f.sid
    (re.compile(r"(?<![\w.])(at|f\.sid)=[^&\s]+"), r"\1=<redacted:secret>"),
    # 账号邮箱（排除路径中的 @）
    (
        re.compile(
            r"(?<![\w.%+/\\-])"
            r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,63}"
            r"(?![\w.-]{0,253}[/\\])",
            re.IGNORECASE,
        ),
        "<redacted:email>",
    ),
    # reCAPTCHA Enterprise token（0cAF / 03AF 前缀）
    (re.compile(r"(?:0cAF|03AF)[A-Za-z0-9_-]{100,}"), _REDACTED_TOKEN),
)
_WHITESPACE_TOKEN = re.compile(r"\S+")
ERROR_DETAIL_MAX_CHARS = 500


def _drop_signed_query_token(match: re.Match[str]) -> str:
    token = match.group()
    lowered = token.lower()
    return (
        _REDACTED_URL
        if any(marker in lowered for marker in SENSITIVE_QUERY_KEYS)
        else token
    )


@dataclass(frozen=True)
class PromptFields:
    prompt: str | None
    prompt_hash: str | None
    prompt_redacted: bool


def prompt_fields(prompt: str | None, *, mode: PromptMode) -> PromptFields:
    if prompt is None:
        return PromptFields(prompt=None, prompt_hash=None, prompt_redacted=False)
    digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    if mode == "redacted":
        return PromptFields(prompt=None, prompt_hash=digest, prompt_redacted=True)
    return PromptFields(prompt=prompt, prompt_hash=digest, prompt_redacted=False)


def redact_metadata(value: Any) -> Any:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        d = cast("dict[str, Any]", value)
        for key, item in d.items():
            lowered: str = key.lower()
            if lowered in {
                "token",
                "recaptchatoken",
                "sessionid",
                "session_id",
                "access_token",
                "refresh_token",
                "apikey",
            }:
                out[key] = _REDACTED_TOKEN
            elif lowered in {"authorization", "cookie", "set-cookie"}:
                out[key] = "<redacted:secret>"
            elif lowered in SENSITIVE_URL_KEYS and isinstance(item, str):
                out[key] = _REDACTED_URL
            else:
                out[key] = redact_metadata(item)
        return out
    if isinstance(value, list):
        items = cast("list[Any]", value)
        return [redact_metadata(item) for item in items]
    if isinstance(value, str) and any(
        marker in value.lower() for marker in SENSITIVE_QUERY_KEYS
    ):
        return _REDACTED_URL
    return value


def redact_error_detail(detail: str) -> str:
    """脱敏自由文本错误详情并截断到安全长度。"""
    return scrub_secrets(detail)[:ERROR_DETAIL_MAX_CHARS]


def scrub_secrets(text: str) -> str:
    """脱敏文本中的凭据、token、邮箱与签名 URL（不截断）。"""
    for pattern, replacement in _SECRET_TEXT_PATTERNS:
        text = pattern.sub(replacement, text)
    return _WHITESPACE_TOKEN.sub(_drop_signed_query_token, text)


def redact_sensitive_text(text: str) -> str:
    """脱敏并截断自由文本中的敏感信息。"""
    if not text:
        return ""
    return redact_error_detail(text)
