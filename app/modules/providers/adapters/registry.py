from collections.abc import Callable

from app.modules.providers.adapters.base import ProviderAdapter

_REGISTRY: dict[str, type[ProviderAdapter]] = {}


def register_adapter(key: str) -> Callable[[type[ProviderAdapter]], type[ProviderAdapter]]:
    def _wrap(cls: type[ProviderAdapter]) -> type[ProviderAdapter]:
        if key in _REGISTRY:
            raise ValueError(f"Adapter '{key}' already registered")
        _REGISTRY[key] = cls
        return cls

    return _wrap


def get_adapter_class(key: str) -> type[ProviderAdapter]:
    try:
        return _REGISTRY[key]
    except KeyError:
        raise KeyError(f"Unknown adapter '{key}'. Registered: {sorted(_REGISTRY)}") from None


def registered_adapters() -> list[str]:
    return sorted(_REGISTRY)
