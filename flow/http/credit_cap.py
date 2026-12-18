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
    """Use an explicit CLI cap when supplied; otherwise use the environment setting."""
    return cli_value if cli_value is not None else configured
