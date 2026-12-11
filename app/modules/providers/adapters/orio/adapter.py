"""Orio vendor adapter: one Bazarify provider = one Orio vendor (acno) and the stores an admin
enabled for it. Vendors are discovered and imported through the vendor directory
(app/modules/sources); this adapter only syncs one vendor's products.

Field mapping (checked against the live API, 2026-12):
  id               -> external_id (SKUs repeat within a vendor, ids don't)
  product_name     -> title
  price            -> selling price; compare_at_price -> "was" price when higher
  on_sale=Y + 0 < sale_price < price -> sale_price is the selling price, price the "was" price
  sku_code         -> sku
  product_weight   -> kg -> grams (0 = unknown)
  image (filename) -> https://oms.getorio.com/uploads/<acno>/<image>
  customer_platform_id -> store

Not provided by Orio yet: stock quantity, variants (a "variable" product arrives as one row),
category, brand, description, extra images, order API. Products are treated as in stock while
listed; orders stay disabled (supports_orders = False) until Orio's order API is integrated.
"""

from collections.abc import AsyncIterator
from decimal import Decimal, InvalidOperation
from typing import Any, ClassVar
from urllib.parse import quote

from pydantic import BaseModel, Field, SecretStr

from app.core.config import get_settings
from app.modules.providers.adapters.base import ProductPage, ProviderAdapter, RawProduct
from app.modules.providers.adapters.orio.client import DEFAULT_BASE_URL, OrioClient, OrioError
from app.modules.providers.adapters.registry import register_adapter
from app.modules.providers.normalized import (
    NormalizedProduct,
    NormalizedStore,
    NormalizedVariant,
    StockStatus,
)

IMAGE_BASE = "https://oms.getorio.com/uploads"


class OrioStore(BaseModel):
    id: int  # customer_platform_id
    name: str = Field(max_length=200)
    domain: str | None = None


class OrioConfig(BaseModel):
    token: SecretStr | None = None  # legacy; ORIO_API_TOKEN in .env takes precedence
    acno: str = Field(pattern=r"^[A-Z]{2}-\d{1,10}$")
    stores: list[OrioStore] = Field(default_factory=list)  # enabled stores only
    api_base_url: str = DEFAULT_BASE_URL
    image_base_url: str = IMAGE_BASE
    page_size: int = Field(default=500, ge=10, le=1000)


def _money(value: Any) -> Decimal | None:
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return d.quantize(Decimal("0.01")) if d > 0 else None


def prices(p: dict[str, Any]) -> tuple[Decimal | None, Decimal | None]:
    """(selling price, compare-at "was" price)."""
    price, sale, compare = (
        _money(p.get("price")),
        _money(p.get("sale_price")),
        _money(p.get("compare_at_price")),
    )
    if str(p.get("on_sale", "")).upper() == "Y" and sale and price and sale < price:
        return sale, max(price, compare or price)
    return price, compare if (compare and price and compare > price) else None


@register_adapter("orio")
class OrioAdapter(ProviderAdapter):
    config_model: ClassVar[type[BaseModel]] = OrioConfig
    supports_incremental: ClassVar[bool] = False  # no updated_since filter in the API
    supports_stores: ClassVar[bool] = True
    config: OrioConfig

    def __init__(self, ctx: Any, transport: Any = None) -> None:
        super().__init__(ctx)
        self._transport = transport
        self._client: OrioClient | None = None

    @property
    def client(self) -> OrioClient:
        if self._client is None:
            env = get_settings().orio_api_token
            token = env if env is not None and env.get_secret_value().strip() else self.config.token
            if token is None:
                raise OrioError("ORIO_API_TOKEN is not set in the API's .env", auth=True)
            self._client = OrioClient(
                token.get_secret_value().strip(), self.config.api_base_url, transport=self._transport
            )
        return self._client

    async def iter_products(self, *, cursor: str | None = None) -> AsyncIterator[ProductPage]:
        size = self.config.page_size
        for store in self.config.stores:
            offset = 0
            while True:
                rows = await self.client.products(self.config.acno, store.id, limit=size, offset=offset)
                items = [
                    RawProduct(external_id=str(r["id"]), payload={**r, "_store_id": store.id})
                    for r in rows
                    if r.get("id") is not None and str(r.get("acno", self.config.acno)) == self.config.acno
                ]
                yield ProductPage(items=items)
                if len(rows) < size:
                    break
                offset += size

    def image_url(self, filename: str) -> str | None:
        name = (filename or "").strip()
        if not name:
            return None
        if name.startswith(("http://", "https://")):
            return name
        return f"{self.config.image_base_url.rstrip('/')}/{quote(self.config.acno)}/{quote(name)}"

    def normalize(self, external_id: str, payload: dict[str, Any]) -> NormalizedProduct:
        price, compare = prices(payload)
        if price is None:
            raise ValueError("no price")
        title = " ".join(str(payload.get("product_name") or "").split())
        if not title:
            raise ValueError("no title")
        weight = _money(payload.get("product_weight"))
        image = self.image_url(str(payload.get("image") or ""))
        attributes = {"orio_type": str(payload.get("type") or "simple")}
        return NormalizedProduct(
            external_id=external_id,
            title=title[:300],
            weight_grams=int(weight * 1000) if weight else None,
            image_urls=[image] if image else [],  # validated to HttpUrl
            store_external_id=str(payload["_store_id"]) if payload.get("_store_id") is not None else None,
            attributes=attributes,
            variants=[
                NormalizedVariant(
                    sku=str(payload.get("sku_code") or "")[:100] or None,
                    price=price,
                    compare_at_price=compare,
                    currency="PKR",
                    stock_status=StockStatus.IN_STOCK,  # listed = sellable; Orio sends no quantity
                )
            ],
        )

    async def list_stores(self) -> list[NormalizedStore]:
        return [
            NormalizedStore(external_id=str(s.id), name=s.name[:200] or str(s.id)) for s in self.config.stores
        ]

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
