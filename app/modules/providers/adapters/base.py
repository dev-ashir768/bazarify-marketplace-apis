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

from app.modules.providers.normalized import NormalizedProduct, NormalizedStore
from app.modules.providers.order_contract import VendorOrderRequest, VendorOrderResult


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

    # --- Images (optional) ------------------------------------------------------------------------
    @classmethod
    def image_upgrade_candidates(cls, url: str) -> list[str]:
        """Provider-specific URLs for a larger version of `url` (tried when an image is low-res or
        blurry). Pure: no I/O. Generic CDN rules (Shopify, WordPress, ?w=) are applied anyway."""
        return []

    # --- Stores (optional: providers that host several sellers/storefronts) ---------------------
    supports_stores: ClassVar[bool] = False

    async def list_stores(self) -> list[NormalizedStore]:
        """All stores currently listed by the provider. Products reference them through
        NormalizedProduct.store_external_id."""
        raise NotImplementedError

    # --- Orders (optional: only vendors whose API accepts orders) -------------------------------
    #: True when the adapter implements place_order / lookup_order / get_order.
    supports_orders: ClassVar[bool] = False
    #: True when the vendor API can cancel an order.
    supports_cancel: ClassVar[bool] = False
    #: False when the vendor API can't report an order's status: no polling, admins update it.
    supports_order_status: ClassVar[bool] = True

    @classmethod
    def can_order(cls) -> bool:
        """Checkout may send orders to this vendor (implemented and switched on)."""
        return cls.supports_orders

    async def place_order(self, request: VendorOrderRequest) -> VendorOrderResult:
        """Create the order at the vendor. Raise VendorOrderError on failure."""
        raise NotImplementedError

    async def lookup_order(self, reference: str) -> VendorOrderResult | None:
        """Find an order we may already have placed (by our reference). Used before retrying a
        submission whose outcome is unknown (e.g. timeout), so a retry never duplicates it."""
        raise NotImplementedError

    async def get_order(self, external_order_id: str) -> VendorOrderResult:
        """Current status at the vendor (polled periodically)."""
        raise NotImplementedError

    async def cancel_order(self, external_order_id: str) -> VendorOrderResult:
        raise NotImplementedError

    async def aclose(self) -> None:  # noqa: B027 - optional hook
        """Release resources (HTTP clients, ...)."""
