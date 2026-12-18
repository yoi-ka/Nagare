"""Transport strategy registry + selection factory."""

from core import ConfigurationError

from ..schemas import FlowTransportStrategy

_DEFAULT_TRANSPORT = "direct_http"


def _registry() -> dict[str, type[FlowTransportStrategy]]:
    """Lazy registry import — keeps the factory cheap to import."""
    from ..http import DirectHttpTransport

    return {
        "direct_http": DirectHttpTransport,
    }


def transport_choices() -> list[str]:
    """Strategy keys exposed in CLI ``--transport`` Choice lists."""
    return list(_registry())


def resolve_transport_name(name: str | None = None) -> str:
    """Resolve effective strategy key."""
    return name or _DEFAULT_TRANSPORT


def make_transport(name: str | None = None) -> FlowTransportStrategy:
    """Resolve and instantiate the configured transport strategy."""
    resolved = resolve_transport_name(name)
    registry = _registry()
    klass = registry.get(resolved)
    if klass is None:
        msg = f"Transport {resolved!r} is not registered. Valid options: {sorted(registry)}."
        raise ConfigurationError(msg)
    return klass()


__all__ = [
    "FlowTransportStrategy",
    "make_transport",
    "resolve_transport_name",
    "transport_choices",
]
