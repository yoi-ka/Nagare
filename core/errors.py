import json
from typing import Any, Literal, TypedDict, cast

__all__ = [
    "CONTENT_SAFETY_REASONS",
    "EXIT_CODE_MAP",
    "RETRYABLE_ERRORS",
    "RETRY_ACTIONS",
    "AuthBrowserRejectedError",
    "AuthExpiredError",
    "AuthLoginTimeoutError",
    "AuthMissingError",
    "BrowserSessionClosedError",
    "Charged",
    "ConfigurationError",
    "ContentPolicyError",
    "CreditCapExceededError",
    "FlowAccountChooserError",
    "FlowApiError",
    "GFlowError",
    "IdentityRecheckPendingError",
    "MediaDownloadError",
    "NetworkError",
    "NextAction",
    "PermissionDeniedError",
    "ProblemDetails",
    "ProfileEngineDowngradeError",
    "ProfileLockedError",
    "RateLimitError",
    "RecaptchaError",
    "ReferenceNotFoundError",
    "SecurityError",
    "TransportTimeoutError",
    "WafRejectionError",
    "WireFormatError",
    "classify_content_safety",
    "exit_code_for",
    "is_retryable",
    "outcome_members",
]

Charged = Literal["no", "maybe", "yes"]
NextAction = Literal[
    "retry", "retry_after", "wait", "reauth", "fix_input", "reconcile", "none"
]
RETRY_ACTIONS: frozenset[str] = frozenset({"retry", "retry_after"})

CONTENT_SAFETY_REASONS: frozenset[str] = frozenset(
    {
        "PUBLIC_ERROR_UNSAFE_GENERATION",
        "PUBLIC_ERROR_UNSAFE_CONTENT",
        "PUBLIC_ERROR_UNSAFE_FACE",
        "PUBLIC_ERROR_UNSAFE_IDENTITY",
    }
)


def outcome_members(charged: Charged, next_action: NextAction) -> dict[str, Any]:
    return {
        "charged": charged,
        "next_action": next_action,
        "retryable": next_action in RETRY_ACTIONS,
    }


def classify_content_safety(body: object) -> str | None:
    parsed: object = body
    if isinstance(parsed, str):
        try:
            parsed = json.loads(parsed)
        except json.JSONDecodeError, ValueError:
            return None
    if not isinstance(parsed, dict):
        return None
    error_obj = cast("dict[str, Any]", parsed).get("error")
    if not isinstance(error_obj, dict):
        return None
    details = cast("dict[str, Any]", error_obj).get("details")
    if not isinstance(details, list):
        return None
    for item in cast("list[Any]", details):
        if isinstance(item, dict):
            reason = cast("dict[str, Any]", item).get("reason", "")
            if reason in CONTENT_SAFETY_REASONS:
                return cast("str", reason)
    return None


class ProblemDetails(TypedDict, total=False):
    type: str
    title: str
    status: int
    detail: str
    instance: str
    remediation_hint: str
    route: str
    charged: Charged
    next_action: NextAction
    operation_id: str
    retry_after: float
    completed_media_ids: list[str]
    quoted: int | None
    max_credits: int


class GFlowError(Exception):
    problem_type: str = ""
    title: str = "Error"
    retryable: bool | None = None
    charged: Charged = "maybe"
    next_action: NextAction = "none"
    operation_id: str = ""

    def __init__(
        self,
        detail: str = "",
        *,
        status: int | None = None,
        instance: str | None = None,
        route: str = "",
        remediation_hint: str | None = None,
        retryable: bool | None = None,
        charged: Charged | None = None,
        next_action: NextAction | None = None,
        operation_id: str | None = None,
    ) -> None:
        message = self.title if not detail else f"{self.title}: {detail}"
        super().__init__(message)
        self.detail = detail
        self.status = status
        self.instance = instance or ""
        self.route = route
        if retryable is not None:
            self.retryable = retryable
        self.remediation_hint = remediation_hint or ""
        if charged is not None:
            self.charged = charged
        if operation_id is not None:
            self.operation_id = operation_id
        if next_action is not None:
            self.next_action = next_action
            if retryable is None:
                self.retryable = next_action in RETRY_ACTIONS

    def resolved_next_action(self) -> NextAction:
        retryable = is_retryable(self)
        if (self.next_action in RETRY_ACTIONS) == retryable:
            return self.next_action
        if retryable:
            return "retry"
        return "none" if self.charged == "no" else "reconcile"

    def to_problem_details(self) -> ProblemDetails:
        out: ProblemDetails = {
            "type": self.problem_type or type(self).__name__,
            "title": self.title,
        }
        if self.status is not None:
            out["status"] = self.status
        if self.detail:
            out["detail"] = self.detail
        if self.instance:
            out["instance"] = self.instance
        if self.remediation_hint:
            out["remediation_hint"] = self.remediation_hint
        if self.route:
            out["route"] = self.route
        out["charged"] = self.charged
        out["next_action"] = self.resolved_next_action()
        if self.operation_id:
            out["operation_id"] = self.operation_id
        return out


class FlowApiError(GFlowError):
    title = "Flow API error"

    def __init__(self, *args: Any, code: int | None = None, **kwargs: Any) -> None:
        self.code = code
        if args and isinstance(args[0], int) and not isinstance(args[0], bool):
            status = args[0]
            body = args[1] if len(args) > 1 else ""
            route_kw = kwargs.pop("route", "")
            super().__init__(
                f"HTTP {status}: {body[:200]}",
                status=status,
                instance=kwargs.pop("instance", None),
                route=route_kw,
                remediation_hint=kwargs.pop("remediation_hint", None),
                retryable=kwargs.pop("retryable", None),
                charged=kwargs.pop("charged", None),
                next_action=kwargs.pop("next_action", None),
                operation_id=kwargs.pop("operation_id", None),
            )
            self.body = body
        else:
            super().__init__(*args, **kwargs)
            self.body = ""


class AuthExpiredError(FlowApiError):
    next_action = "reauth"
    title = "Authentication expired"


class AuthMissingError(GFlowError):
    charged = "no"
    next_action = "reauth"
    title = "Authentication missing"


class AuthLoginTimeoutError(GFlowError):
    charged = "no"
    next_action = "reauth"
    title = "Login timed out"


class AuthBrowserRejectedError(GFlowError):
    charged = "no"
    next_action = "reauth"
    title = "Login rejected by browser"


class IdentityRecheckPendingError(GFlowError):
    charged = "no"
    next_action = "reauth"
    title = "Identity recheck pending"


class RateLimitError(FlowApiError):
    charged = "no"
    next_action = "retry_after"
    title = "Rate limit or quota hit"
    retry_after: float | None = None

    def __init__(
        self,
        detail: str = "",
        *,
        status: int | None = None,
        code: int | None = None,
        instance: str | None = None,
        route: str = "",
        remediation_hint: str | None = None,
        retry_after: float | None = None,
        charged: Charged | None = None,
        retryable: bool | None = None,
        next_action: NextAction | None = None,
    ) -> None:
        super().__init__(
            detail,
            status=status,
            code=code,
            instance=instance,
            route=route,
            remediation_hint=remediation_hint,
            charged=charged,
            retryable=retryable,
            next_action=next_action,
        )
        self.retry_after = retry_after

    def to_problem_details(self) -> ProblemDetails:
        pd = super().to_problem_details()
        if (
            self.retry_after is not None
            and self.resolved_next_action() == "retry_after"
        ):
            pd["retry_after"] = self.retry_after
        return pd


class PermissionDeniedError(FlowApiError):
    charged: Charged = "no"
    next_action: NextAction = "fix_input"
    retryable: bool | None = False
    title = "Permission denied"


class ContentPolicyError(FlowApiError):
    next_action = "fix_input"
    title = "Content policy rejection"

    def to_problem_details(self) -> ProblemDetails:
        pd = super().to_problem_details()
        pd.pop("status", None)
        return pd


class NetworkError(FlowApiError):
    next_action = "retry"
    title = "Network error"


class MediaDownloadError(NetworkError):
    charged = "no"
    next_action = "retry"
    title = "Media download failed"

    def __init__(self, *args: Any, media_id: str = "", **kwargs: Any) -> None:
        if kwargs.get("retryable") is False:
            kwargs.setdefault("charged", "yes")
            kwargs.setdefault("next_action", "reconcile")
        kwargs.setdefault("operation_id", media_id)
        super().__init__(*args, **kwargs)
        self.media_id = media_id


class WireFormatError(FlowApiError):
    next_action = "reconcile"
    title = "Unexpected response shape"

    def __init__(
        self,
        detail: str = "",
        *,
        status: int | None = None,
        instance: str | None = None,
        route: str = "",
        remediation_hint: str | None = None,
        discovery: dict[str, Any] | None = None,
        charged: Charged | None = None,
    ) -> None:
        super().__init__(
            detail,
            status=status,
            instance=instance,
            route=route,
            remediation_hint=remediation_hint,
            charged=charged,
        )
        self.discovery = discovery or {}


class TransportTimeoutError(GFlowError):
    next_action = "retry"
    title = "Request timed out"


class WafRejectionError(FlowApiError):
    charged = "no"
    next_action = "retry"
    title = "Request rejected by WAF"


class RecaptchaError(GFlowError):
    charged = "no"
    next_action = "reauth"
    title = "reCAPTCHA verification failed"


class FlowAccountChooserError(GFlowError):
    charged = "no"
    next_action = "reauth"
    title = "Google account chooser required"


class BrowserSessionClosedError(GFlowError):
    next_action = "retry"
    title = "Browser session closed"


class ReferenceNotFoundError(GFlowError):
    charged = "no"
    next_action = "fix_input"
    title = "Reference not found"


class CreditCapExceededError(GFlowError):
    title = "Credit cap exceeded"
    charged: Charged = "no"
    next_action: NextAction = "fix_input"
    quoted: int | None = None
    max_credits: int = 0

    def __init__(
        self,
        detail: str = "",
        *,
        quoted: int | None = None,
        max_credits: int = 0,
        route: str = "",
        completed_media_ids: list[str] | None = None,
    ) -> None:
        detail = detail or (
            f"Flow quoted {quoted} credits, exceeding the maximum of {max_credits}."
            if quoted is not None
            else f"Flow's credit quote was unavailable; the maximum is {max_credits}."
        )
        super().__init__(
            detail,
            status=422,
            route=route,
            charged="no",
            next_action="fix_input",
        )
        self.quoted = quoted
        self.max_credits = max_credits
        self.completed_media_ids = completed_media_ids or []

    def to_problem_details(self) -> ProblemDetails:
        out = super().to_problem_details()
        out["quoted"] = self.quoted
        out["max_credits"] = self.max_credits
        if getattr(self, "completed_media_ids", None):
            out["completed_media_ids"] = self.completed_media_ids
        return out


class ConfigurationError(GFlowError):
    charged = "no"
    next_action = "fix_input"
    title = "Configuration error"


class SecurityError(GFlowError):
    charged = "no"
    next_action = "fix_input"
    title = "Security check failed"


class ProfileLockedError(ConfigurationError):
    charged = "no"
    next_action = "wait"
    title = "Profile locked"


class ProfileEngineDowngradeError(ConfigurationError):
    charged = "no"
    next_action = "fix_input"
    title = "Profile requires newer Chromium"


EXIT_CODE_MAP: dict[type[GFlowError], int] = {
    ConfigurationError: 2,
    AuthExpiredError: 3,
    AuthMissingError: 3,
    AuthLoginTimeoutError: 3,
    AuthBrowserRejectedError: 3,
    IdentityRecheckPendingError: 3,
    RateLimitError: 4,
    ContentPolicyError: 5,
    NetworkError: 6,
    TransportTimeoutError: 6,
    WireFormatError: 7,
    WafRejectionError: 10,
    SecurityError: 13,
}


def exit_code_for(exc: GFlowError) -> int:
    for cls, code in EXIT_CODE_MAP.items():
        if isinstance(exc, cls):
            return code
    return 1


RETRYABLE_ERRORS: tuple[type[GFlowError], ...] = (
    WafRejectionError,
    RateLimitError,
    TransportTimeoutError,
    NetworkError,
    BrowserSessionClosedError,
)


def is_retryable(exc: GFlowError) -> bool:
    override = getattr(exc, "retryable", None)
    if isinstance(override, bool):
        return override
    return isinstance(exc, RETRYABLE_ERRORS)
