"""Provider adapter contract.

Every provider gets its own adapter in `adapters/<provider>/`. An adapter only *fetches* and
returns raw provider data; it never touches the DB. The sync engine handles persistence,
change detection, logging and scheduling, so adapters stay small and provider-specific.

To add a provider:
  1. Create `adapters/<name>/adapter.py` with a subclass of `ProviderAdapter`.
  2. Decorate it with `@register_adapter("<name>")` (see registry.py) and import it in adapters/__init__.py.
  3. Create a provider row with `adapter_key="<name>"` and set its credentials via the admin API.
No core module changes are needed.
"""

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, ClassVar

from pydantic import BaseModel

from app.modules.providers.normalized import NormalizedProduct


@dataclass(frozen=True, slots=True)
class RawProduct:
    """One product exactly as the provider returned it."""

    external_id: str
    payload: dict[str, Any]
    source_updated_at: datetime | None = None


@dataclass(slots=True)
class ProductPage:
    items: list[RawProduct]
    # Cursor to persist after this page is stored; enables resuming incremental sync.
    next_cursor: str | None = None


@dataclass(frozen=True, slots=True)
class AdapterContext:
    base_url: str | None
    config: Mapping[str, Any]  # decrypted credentials / settings, validated by `config_model`
    extra: Mapping[str, Any] = field(default_factory=dict)


class ProviderAdapter(ABC):
    #: Pydantic model describing the credentials/config this adapter needs.
    config_model: ClassVar[type[BaseModel]]
    #: Whether `iter_products(since=...)` can return only changed products.
    supports_incremental: ClassVar[bool] = False

    def __init__(self, ctx: AdapterContext) -> None:
        self.ctx = ctx
        self.config = self.config_model.model_validate(dict(ctx.config))

    @abstractmethod
    def iter_products(self, *, cursor: str | None = None) -> AsyncIterator[ProductPage]:
        """Yield pages of products.

        cursor=None  -> full catalog.
        cursor=value -> only products changed since that cursor (if supports_incremental).
        """

    @abstractmethod
    def normalize(self, external_id: str, payload: dict[str, Any]) -> NormalizedProduct:
        """Map one stored raw payload to the provider-neutral shape. Pure function: no I/O.

        Raise ValueError (or pydantic.ValidationError) for payloads that cannot be mapped;
        the normalizer logs and skips them.
        """

    async def aclose(self) -> None:  # noqa: B027 - optional hook
        """Release resources (HTTP clients, ...)."""
