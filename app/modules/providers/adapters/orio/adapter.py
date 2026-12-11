"""Orio vendor adapter: one Bazarify provider = one Orio vendor (acno) and the stores an admin
enabled for it. Vendors are discovered and imported through the vendor directory
(app/modules/sources); this adapter only syncs one vendor's products.

Field mapping (checked against the live API, 2026-12):
  id               -> external_id (SKUs repeat within a vendor, ids don't)
  product_name     -> title; description (HTML) -> plain text
  price            -> selling price; compare_at_price -> "was" price when higher
  on_sale=Y + 0 < sale_price < price -> sale_price is the selling price, price the "was" price
  sku_code         -> sku
  product_weight   -> kg -> grams (0 = unknown)
  image (filename) -> https://oms.getorio.com/uploads/<acno>/<image>
  customer_platform_id -> store
  inventory[]      -> stock + warehouse locations (kept on the offer)
  variations[]     -> one variant each (variation_id, sku, price, attribute_label, inventory);
                      for a variable product the outer price/sku/inventory are ignored

Not provided by Orio yet: category, brand, extra images, order status/lookup/cancel.

Orders (POST create_order, COD): switched on by ORIO_ORDERS_ENABLED. Our city -> OMS
destination_city_id comes from Orio's cities API (orio/cities.py). variation_id is the
variant's external id and location_id comes from the offer's synced locations, so placing an
order calls nothing but create_order. Orio has no status API, so admins update order status.
"""

import html
import re
from collections.abc import AsyncIterator
from decimal import Decimal, InvalidOperation
from typing import Any, ClassVar
from urllib.parse import quote

from pydantic import BaseModel, Field, SecretStr

from app.core.config import get_settings
from app.modules.providers.adapters.base import ProductPage, ProviderAdapter, RawProduct
from app.modules.providers.adapters.orio import cities
from app.modules.providers.adapters.orio.client import (
    DEFAULT_BASE_URL,
    OrioClient,
    OrioError,
    OrioUnknownOutcome,
)
from app.modules.providers.adapters.registry import register_adapter
from app.modules.providers.normalized import (
    NormalizedProduct,
    NormalizedStore,
    NormalizedVariant,
    StockLocation,
    StockStatus,
)
from app.modules.providers.order_contract import (
    OrderLine,
    VendorOrderError,
    VendorOrderRequest,
    VendorOrderResult,
    VendorOrderState,
)

IMAGE_BASE = "https://oms.getorio.com/uploads"
COD = 1  # payment_method_id: 1 = COD, 2 = prepaid
PK_MOBILE = re.compile(r"^(03\d{9}|\+923\d{9})$")
# Per-order messages Orio says are safe to retry (nothing was created).
RETRYABLE_MESSAGES = ("failed to communicate with order processing service",)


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


def locations(inventory: Any) -> list[StockLocation]:
    out = []
    for r in inventory if isinstance(inventory, list) else []:
        if not isinstance(r, dict) or not isinstance(r.get("location_id"), int):
            continue
        try:
            qty: int | None = int(str(r.get("quantity")))
        except (TypeError, ValueError):
            qty = None
        out.append(
            StockLocation(
                location_id=r["location_id"],
                name=str(r.get("location_name") or "")[:200] or None,
                quantity=qty,
                is_default=str(r.get("default")) == "1",
            )
        )
    return out


def stock(inventory: Any, policy: Any) -> dict[str, Any]:
    """Stock fields for a variant from Orio's inventory rows.

    No location -> out of stock (an order needs a warehouse). inventory_policy 1 (keep selling)
    or a negative quantity (not tracked) -> in stock, quantity unknown. Else the sum.
    """
    locs = locations(inventory)
    if not locs:
        return {"locations": [], "stock_status": StockStatus.OUT_OF_STOCK}
    if str(policy) == "1" or any(loc.quantity is None or loc.quantity < 0 for loc in locs):
        return {"locations": locs, "stock_status": StockStatus.IN_STOCK}
    return {"locations": locs, "stock_quantity": sum(loc.quantity or 0 for loc in locs)}


_TAG = re.compile(r"<[^>]+>")
_BREAK = re.compile(r"<\s*(br|/p|/li|/h[1-6]|/div)\s*/?>", re.I)


def html_to_text(value: Any) -> str | None:
    """Orio descriptions are HTML, often entity-escaped: plain text with paragraph breaks."""
    text = html.unescape(str(value or ""))
    text = _BREAK.sub("\n", text)
    text = html.unescape(_TAG.sub("", text))
    lines = [" ".join(line.split()) for line in text.splitlines()]
    out = "\n".join(line for line in lines if line)
    return out[:10000] or None


def pick_location(inventory: list[Any], quantity: int) -> int | None:
    """Warehouse to ship from: the default location if it has stock, else one that does, else the
    default (negative quantity = not tracked)."""
    rows = [r for r in inventory if isinstance(r, dict) and isinstance(r.get("location_id"), int)]
    if not rows:
        return None
    rows.sort(key=lambda r: not (r.get("is_default") or str(r.get("default")) == "1"))  # default first

    def enough(r: dict[str, Any]) -> bool:
        try:
            q = int(str(r.get("quantity")))
        except (TypeError, ValueError):
            return True  # not tracked
        return q < 0 or q >= quantity

    return int(next((r for r in rows if enough(r)), rows[0])["location_id"])


@register_adapter("orio")
class OrioAdapter(ProviderAdapter):
    config_model: ClassVar[type[BaseModel]] = OrioConfig
    supports_incremental: ClassVar[bool] = False  # no updated_since filter in the API
    supports_stores: ClassVar[bool] = True
    supports_orders: ClassVar[bool] = True
    supports_order_status: ClassVar[bool] = False  # no status API: admins update it
    config: OrioConfig

    @classmethod
    def can_order(cls) -> bool:
        return get_settings().orio_orders_enabled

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
        title = " ".join(str(payload.get("product_name") or "").split())
        if not title:
            raise ValueError("no title")
        weight = _money(payload.get("product_weight"))
        image = self.image_url(str(payload.get("image") or ""))
        variations = [
            v for v in payload.get("variations") or [] if isinstance(v, dict) and v.get("variation_id")
        ]
        if variations:  # variable product: every variation is a variant; the outer row is ignored
            variants = [self._variation(v, payload) for v in variations]
            variants = [v for v in variants if v is not None]
        else:
            price, compare = prices(payload)
            variants = [] if price is None else [
                NormalizedVariant(
                    sku=str(payload.get("sku_code") or "")[:100] or None,
                    price=price,
                    compare_at_price=compare,
                    currency="PKR",
                    **stock(payload.get("inventory"), payload.get("inventory_policy")),
                )
            ]  # fmt: skip
        if not variants:
            raise ValueError("no price")
        return NormalizedProduct(
            external_id=external_id,
            title=title[:300],
            description=html_to_text(payload.get("description")),
            weight_grams=int(weight * 1000) if weight else None,
            image_urls=[image] if image else [],  # validated to HttpUrl
            store_external_id=str(payload["_store_id"]) if payload.get("_store_id") is not None else None,
            attributes={"orio_type": str(payload.get("type") or "simple")},
            variants=variants,
        )

    def _variation(self, v: dict[str, Any], product: dict[str, Any]) -> NormalizedVariant | None:
        price, compare = prices(
            {
                "price": v.get("price"),
                "sale_price": v.get("sale_price"),
                "on_sale": product.get("on_sale"),
                "compare_at_price": product.get("compare_at_price"),
            }
        )
        if price is None:
            return None
        values = [str(x).strip() for x in v.get("attribute_values") or [] if str(x).strip()]
        label = str(v.get("attribute_label") or " / ".join(values)).strip()
        return NormalizedVariant(
            external_variant_id=str(v["variation_id"]),
            sku=str(v.get("sku_code") or "")[:100] or None,
            title=label[:300] or None,
            options={"Variant": label[:100]} if label else {},
            price=price,
            compare_at_price=compare,
            currency="PKR",
            **stock(v.get("inventory"), v.get("inventory_policy")),
        )

    async def list_stores(self) -> list[NormalizedStore]:
        return [
            NormalizedStore(external_id=str(s.id), name=s.name[:200] or str(s.id)) for s in self.config.stores
        ]

    # --- Orders --------------------------------------------------------------------------------
    async def resolve_city(self, name: str) -> int:
        try:
            found = await cities.city_id(name)
        except cities.CitiesError as exc:  # nothing sent to Orio yet: safe to retry
            raise VendorOrderError(f"Couldn't load Orio cities: {exc}", retryable=True) from exc
        if found is None:
            raise VendorOrderError(
                f"'{name}' is not in Orio's city list (map it in ORIO_CITY_IDS)", retryable=False
            )
        return found

    def resolve_line(self, line: OrderLine) -> dict[str, int]:
        """product_id + variation_id + location_id from our synced data (no Orio call)."""
        try:
            product_id = int(line.external_product_id)
            variation_id = int(line.external_variant_id or 0)
        except ValueError as exc:
            raise VendorOrderError(
                f"Not an Orio product/variation id: {line.external_product_id}/{line.external_variant_id}",
                retryable=False,
            ) from exc
        location = pick_location(line.locations, line.quantity)
        if location is None:
            raise VendorOrderError(
                f"Orio product {product_id} has no warehouse location in the last sync", retryable=False
            )
        return {
            "product_id": product_id,
            "variation_id": variation_id,
            "location_id": location,
            "quantity": line.quantity,
        }

    def order_payload(
        self, req: VendorOrderRequest, city_id: int, lines: list[dict[str, int]]
    ) -> dict[str, Any]:
        """Our order -> one create_order order object. Raises VendorOrderError (permanent) when
        something Orio needs is missing, so the admin sees why instead of an Orio rejection."""
        c = req.customer
        phone = c.phone.replace(" ", "")
        if not PK_MOBILE.match(phone):
            raise VendorOrderError(f"Orio needs a Pakistani mobile number, got {phone}", retryable=False)
        address = ", ".join(p for p in (c.address_line.strip(), (c.area or "").strip()) if p)
        return {
            "acno": self.config.acno,
            "order_ref": req.reference,
            "payment_method_id": COD,
            "destination_city_id": city_id,
            "city_name": c.city,
            "consignee_name": c.name,
            "consignee_contact": phone,
            "consignee_address": address,
            "consignee_email": c.email or None,
            "remarks": c.notes or None,
            "shipping_charges": float(req.delivery_fee),
            "line_items": lines,
        }

    async def place_order(self, request: VendorOrderRequest) -> VendorOrderResult:
        city_id = await self.resolve_city(request.customer.city)
        lines = [self.resolve_line(line) for line in request.lines]
        order = self.order_payload(request, city_id, lines)
        try:
            row = await self.client.create_order(order)
        except OrioUnknownOutcome as exc:
            raise VendorOrderError(
                f"Unknown whether Orio created {request.reference} ({exc}). Check Orio OMS for this "
                "order_ref before retrying, or a retry may create a duplicate.",
                retryable=False,
            ) from exc
        except OrioError as exc:
            raise VendorOrderError(str(exc), retryable=False) from exc
        message = str(row.get("message") or "")
        if str(row.get("status")) == "1" and row.get("order_id"):
            return VendorOrderResult(
                external_order_id=str(row["order_id"]),
                state=VendorOrderState.SUBMITTED,
                raw=row,
                vendor_status=message[:200] or None,
            )
        errors = [str(e) for e in row.get("errors") or []]
        detail = "; ".join([message, *errors]).strip("; ") or "Orio rejected the order"
        retryable = message.lower().startswith(RETRYABLE_MESSAGES)
        raise VendorOrderError(detail[:1000], retryable=retryable)

    async def lookup_order(self, reference: str) -> VendorOrderResult | None:
        # No lookup API. Only reached after a failure Orio documents as "nothing created".
        return None

    async def get_order(self, external_order_id: str) -> VendorOrderResult:
        raise VendorOrderError("Orio has no order status API", retryable=False)

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
