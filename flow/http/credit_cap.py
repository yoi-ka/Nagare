"""Per-command credit budget cap enforcement."""

from core import CreditCapExceededError


def enforce_credit_cap(
    *, quoted: int | None, max_credits: int | None, route: str = ""
) -> int | None:
    """Fail closed for an unreadable quote when a cap is active."""
    if max_credits is None:
        return quoted
    if quoted is None or quoted > max_credits:
        raise CreditCapExceededError(
            quoted=quoted, max_credits=max_credits, route=route
        )
    return quoted


def resolve_max_credits(cli_value: int | None, configured: int | None) -> int | None:
    """配置值为硬上限，调用参数仅可进一步收紧而不能放宽。"""
    if cli_value is None:
        return configured
    if configured is None:
        return cli_value
    return min(cli_value, configured)
