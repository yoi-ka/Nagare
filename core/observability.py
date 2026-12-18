import contextvars
import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any

from .config import (
    LogFormat,
    LogLevel,
)
from .errors import (
    ContentPolicyError,
    GFlowError,
    WireFormatError,
)

_LEVELS: dict[LogLevel, int] = {
    LogLevel.DEBUG: logging.DEBUG,
    LogLevel.INFO: logging.INFO,
    LogLevel.WARNING: logging.WARNING,
    LogLevel.ERROR: logging.ERROR,
}

__all__ = [
    "Logger",
    "bind_contextvars",
    "clear_contextvars",
    "configure_logging",
    "emit_error_event",
    "emit_unhandled_event",
    "get_contextvars",
    "get_logger",
    "resolves_to_json",
    "set_log_level",
    "unbind_contextvars",
]

_log_ctx: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "nagare_log_ctx", default=None
)
_json_mode: bool = False


class _StderrHandler(logging.Handler):

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            stream = sys.stderr
            stream.write(msg + "\n")
            stream.flush()
        except Exception:
            self.handleError(record)


class _UnifiedFormatter(logging.Formatter):

    def format(self, record: logging.LogRecord) -> str:
        fields = getattr(record, "_nagare_fields", None)
        logger_name = getattr(record, "_nagare_logger", None)
        message = record.getMessage()

        if _json_mode:
            payload: dict[str, Any] = {
                "ts": datetime.now(UTC).isoformat(),
                "level": record.levelname.lower(),
                "event": message,
            }
            if fields:
                payload.update(fields)
            if logger_name:
                payload["logger"] = logger_name
            elif not record.name.startswith("nagare"):
                payload["logger"] = record.name
            if record.exc_info:
                payload["exc"] = self.formatException(record.exc_info)
            return json.dumps(payload, default=str, ensure_ascii=False)

        ts = datetime.now().strftime("%H:%M:%S")
        extra = " ".join(f"{k}={v!r}" for k, v in fields.items()) if fields else ""
        line = f"{ts} [{record.levelname}] {message}" + (f" {extra}" if extra else "")
        if record.exc_info:
            line += f"\n{self.formatException(record.exc_info)}"
        return line


_handler = _StderrHandler()
_handler.setFormatter(_UnifiedFormatter())

_root_logger = logging.getLogger()
if not _root_logger.handlers:
    _root_logger.addHandler(_handler)
    _root_logger.setLevel(logging.WARNING)

_base_logger = logging.getLogger("nagare")
_base_logger.setLevel(logging.WARNING)

for _noisy in ("httpx", "httpcore"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)


def bind_contextvars(**kwargs: Any) -> None:
    current = dict(_log_ctx.get() or {})
    current.update(kwargs)
    _log_ctx.set(current)


def unbind_contextvars(*keys: str) -> None:
    current = dict(_log_ctx.get() or {})
    for key in keys:
        current.pop(key, None)
    _log_ctx.set(current)


def clear_contextvars() -> None:
    _log_ctx.set({})


def get_contextvars() -> dict[str, Any]:
    return dict(_log_ctx.get() or {})


def resolves_to_json(fmt: LogFormat) -> bool:
    if fmt == LogFormat.AUTO:
        return not bool(getattr(sys.stderr, "isatty", lambda: False)())
    return fmt == LogFormat.JSON


def configure_logging(
    log_format: LogFormat = LogFormat.TEXT, log_level: LogLevel = LogLevel.WARNING
) -> None:
    global _json_mode
    _json_mode = resolves_to_json(log_format)
    level = _LEVELS[log_level]
    root = logging.getLogger()
    root.handlers[:] = [_handler]
    root.setLevel(level)
    _base_logger.setLevel(level)


def set_log_level(level: int) -> None:
    logging.getLogger().setLevel(level)
    _base_logger.setLevel(level)


class Logger:

    def __init__(self, name: str | None = None) -> None:
        self._name = name

    def _emit(
        self, level: int, event: str, *, exc_info: Any = None, **kwargs: Any
    ) -> None:
        if not _base_logger.isEnabledFor(level):
            return
        fields = {**(_log_ctx.get() or {}), **kwargs}
        _base_logger.log(
            level,
            event,
            extra={"_nagare_fields": fields, "_nagare_logger": self._name},
            exc_info=exc_info,
        )

    def debug(self, event: str, *, exc_info: Any = None, **kwargs: Any) -> None:
        self._emit(logging.DEBUG, event, exc_info=exc_info, **kwargs)

    def info(self, event: str, *, exc_info: Any = None, **kwargs: Any) -> None:
        self._emit(logging.INFO, event, exc_info=exc_info, **kwargs)

    def warning(self, event: str, *, exc_info: Any = None, **kwargs: Any) -> None:
        self._emit(logging.WARNING, event, exc_info=exc_info, **kwargs)

    def error(self, event: str, *, exc_info: Any = None, **kwargs: Any) -> None:
        self._emit(logging.ERROR, event, exc_info=exc_info, **kwargs)

    def exception(self, event: str, *, exc_info: Any = True, **kwargs: Any) -> None:
        self._emit(logging.ERROR, event, exc_info=exc_info, **kwargs)


def get_logger(name: str | None = None) -> Logger:
    return Logger(name)


def emit_error_event(
    logger: Logger,
    exc: GFlowError,
    *,
    cli_command: str,
) -> None:
    payload: dict[str, Any] = {
        "error_class": type(exc).__name__,
        "problem": exc.to_problem_details(),
        "cli_command": cli_command,
    }
    if isinstance(exc, ContentPolicyError):
        payload["upstream_status"] = exc.status if exc.status is not None else 200
    if isinstance(exc, WireFormatError):
        payload["discovery"] = exc.discovery
    logger.error("error_raised", **payload)


def emit_unhandled_event(
    logger: Logger,
    exc: BaseException,
    *,
    cli_command: str,
) -> None:
    logger.error(
        "error_unhandled",
        exception_class=type(exc).__name__,
        detail=str(exc),
        cli_command=cli_command,
        exc_info=exc,
    )
