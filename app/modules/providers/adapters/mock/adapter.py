"""Mock provider for local development and tests. Generates deterministic fake products.

Not a real provider: real adapters must follow the provider's actual API documentation.

Two mock providers with the same `catalog_seed` describe the *same* real-world products
(same barcodes/brands), which lets you exercise duplicate detection across providers.
"""

import json
import re
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field
from redis.asyncio import Redis

from app.core.config import get_settings
from app.modules.providers.adapters.base import ProductPage, ProviderAdapter, RawProduct
from app.modules.providers.adapters.registry import register_adapter
from app.modules.providers.normalized import NormalizedProduct, NormalizedStore, NormalizedVariant
from app.modules.providers.order_contract import (
    CancelReason,
    VendorOrderError,
    VendorOrderRequest,
    VendorOrderResult,
    VendorOrderState,
)

BRANDS = ["Audionic", "Dany", "Ronin", "Faster", "Zero"]
CATEGORIES = [["Electronics", "Audio"], ["Electronics", "Accessories"], ["Fashion", "Watches"]]


class MockConfig(BaseModel):
    product_count: int = Field(default=25, ge=0, le=10_000)
    page_size: int = Field(default=10, ge=1, le=500)
    # Bump to simulate provider-side changes (prices change -> "updated" on next sync).
    revision: int = 1
    # External ids differ per provider; barcodes/brands are shared via catalog_seed.
    id_prefix: str = "MOCK"
    catalog_seed: int = 0
    include_barcodes: bool = True
    title_suffix: str = ""
    sku_prefix: str = "GAD"
    # Price multiplier so two providers can offer the same product at different prices.
    price_factor: float = Field(default=1.0, gt=0)
    # Orders: "accept" | "fail_transient" (timeouts, retried) | "fail_permanent" (rejected)
    order_mode: str = Field(
        default="accept", pattern="^(accept|fail_transient|fail_permanent|reject_fake|refuse_delivery)$"
    )
    # Each status poll moves an order one step: submitted -> confirmed -> shipped -> delivered.
    auto_progress: bool = True
    # Stores: products are spread round-robin over `store_count` stores; `closed_stores` lists
    # store numbers the provider stopped listing.
    store_count: int = Field(default=0, ge=0, le=100)
    closed_stores: list[int] = Field(default_factory=list)
    # False: send no categories (like Orio), so store default categories apply.
    with_categories: bool = True
    with_brands: bool = True  # False: no brand (like Orio), so store-name brands apply


_PROGRESS = [
    VendorOrderState.SUBMITTED,
    VendorOrderState.CONFIRMED,
    VendorOrderState.SHIPPED,
    VendorOrderState.DELIVERED,
]


@register_adapter("mock")
class MockAdapter(ProviderAdapter):
    config_model = MockConfig
    supports_incremental = True
    supports_stores = True
    supports_orders = True
    supports_cancel = True
    config: MockConfig

    @classmethod
    def image_upgrade_candidates(cls, url: str) -> list[str]:
        # picsum-style ".../<width>/<height>" -> ask for 1600x1600
        m = re.match(r"^(https://picsum\.photos/seed/[^/]+)/(\d+)/(\d+)$", url)
        return [f"{m.group(1)}/1600/1600"] if m and int(m.group(2)) < 1600 else []

    async def list_stores(self) -> list[NormalizedStore]:
        cfg = self.config
        cities = ["Lahore", "Karachi", "Islamabad"]
        return [
            NormalizedStore(
                external_id=f"{cfg.id_prefix}-S{i}", name=f"Store {i} {cfg.id_prefix}", city=cities[i % 3]
            )
            for i in range(cfg.store_count)
            if i not in cfg.closed_stores
        ]

    # --- Orders: kept in Redis so they survive across worker tasks --------------------------------
    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self._redis: Redis | None = None

    @property
    def _r(self) -> Redis:
        if self._redis is None:  # one client per adapter instance (each Celery task has its own loop)
            self._redis = Redis.from_url(str(get_settings().redis_url), decode_responses=True)
        return self._redis

    def _key(self) -> str:
        return f"mock-vendor:{self.config.id_prefix}:orders"

    async def place_order(self, request: VendorOrderRequest) -> VendorOrderResult:
        if self.config.order_mode == "fail_transient":
            raise VendorOrderError("vendor API timeout (simulated)", retryable=True)
        if self.config.order_mode == "fail_permanent":
            raise VendorOrderError("item no longer available at vendor (simulated)", retryable=False)
        existing = await self.lookup_order(request.reference)
        if existing:  # vendor-side idempotency on our reference
            return existing
        external_id = f"{self.config.id_prefix}-ORD-{request.reference}"
        record = {
            "external_id": external_id,
            "state": VendorOrderState.SUBMITTED.value,
            "lines": len(request.lines),
        }
        await self._r.hset(self._key(), request.reference, json.dumps(record))
        await self._r.hset(self._key(), external_id, request.reference)
        return VendorOrderResult(external_order_id=external_id, raw=record)

    async def lookup_order(self, reference: str) -> VendorOrderResult | None:
        raw = await self._r.hget(self._key(), reference)
        if not raw:
            return None
        rec = json.loads(raw)
        return VendorOrderResult(
            external_order_id=rec["external_id"], state=VendorOrderState(rec["state"]), raw=rec
        )

    async def _update(self, external_order_id: str, state: VendorOrderState) -> VendorOrderResult:
        reference = await self._r.hget(self._key(), external_order_id)
        if not reference:
            raise VendorOrderError(f"unknown order {external_order_id}", retryable=False)
        rec = json.loads(await self._r.hget(self._key(), reference) or "{}")
        rec["state"] = state.value
        if state == VendorOrderState.SHIPPED:
            rec["tracking"] = f"TRK{str(reference)[-6:]}"
        await self._r.hset(self._key(), reference, json.dumps(rec))
        return VendorOrderResult(external_order_id, state=state, tracking_number=rec.get("tracking"), raw=rec)

    async def get_order(self, external_order_id: str) -> VendorOrderResult:
        reference = await self._r.hget(self._key(), external_order_id)
        if not reference:
            raise VendorOrderError(f"unknown order {external_order_id}", retryable=False)
        state = VendorOrderState(json.loads(await self._r.hget(self._key(), reference) or "{}")["state"])
        mode = self.config.order_mode
        if mode == "reject_fake" and state == VendorOrderState.SUBMITTED:
            res = await self._update(external_order_id, VendorOrderState.CANCELLED)
            return replace(
                res,
                vendor_status="Fake Order - Verification Failed",
                cancel_reason=CancelReason.FAKE_ORDER,
                reason_text="Customer denied placing the order on confirmation call (+923001234567)",
            )
        if mode == "refuse_delivery" and state == VendorOrderState.SHIPPED:
            res = await self._update(external_order_id, VendorOrderState.RETURNED)
            return replace(
                res,
                vendor_status="RTO - Customer Refused",
                cancel_reason=CancelReason.CUSTOMER_REFUSED,
                reason_text="Refused at door",
            )
        if self.config.auto_progress and state in _PROGRESS[:-1]:
            state = _PROGRESS[_PROGRESS.index(state) + 1]
        return await self._update(external_order_id, state)

    async def cancel_order(self, external_order_id: str) -> VendorOrderResult:
        return await self._update(external_order_id, VendorOrderState.CANCELLED)

    async def aclose(self) -> None:
        if self._redis is not None:
            await self._redis.aclose()

    def _payload(self, i: int) -> dict[str, Any]:
        cfg = self.config
        n = i + cfg.catalog_seed
        base_price = (100 + n * 1.5) * cfg.revision * cfg.price_factor
        payload: dict[str, Any] = {
            "id": f"{cfg.id_prefix}-{i:05d}",
            "title": f"{BRANDS[n % len(BRANDS)]} Gadget {n}{cfg.title_suffix}",
            "description": f"Mock product number {n}.",
            "brand": BRANDS[n % len(BRANDS)],
            "category": CATEGORIES[n % len(CATEGORIES)],
            "sku": f"{cfg.sku_prefix}-{n:05d}",
            "barcode": f"{899000000000 + n}" if cfg.include_barcodes else None,
            "images": [f"https://picsum.photos/seed/mock{n}/800/800"],
            "weight_g": 250 + n,
        }
        if cfg.store_count:
            payload["store"] = f"{cfg.id_prefix}-S{i % cfg.store_count}"
        if n % 4 == 0:  # every 4th product has size variants
            payload["variants"] = [
                {"id": f"{size}", "size": size, "price": round(base_price + d, 2), "stock": (n + d) % 9}
                for d, size in enumerate(["S", "M", "L"])
            ]
        else:
            payload["price"] = round(base_price, 2)
            payload["stock"] = (n * 7) % 50
        return payload

    async def iter_products(self, *, cursor: str | None = None) -> AsyncIterator[ProductPage]:
        cfg = self.config
        now = datetime.now(UTC)
        # Incremental: a cursor equal to the current revision means "nothing changed".
        if cursor is not None and cursor == str(cfg.revision):
            yield ProductPage(items=[], next_cursor=cursor)
            return
        for start in range(0, cfg.product_count, cfg.page_size):
            items = [
                RawProduct(
                    external_id=f"{cfg.id_prefix}-{i:05d}", payload=self._payload(i), source_updated_at=now
                )
                for i in range(start, min(start + cfg.page_size, cfg.product_count))
            ]
            yield ProductPage(items=items, next_cursor=str(cfg.revision))

    def normalize(self, external_id: str, payload: dict[str, Any]) -> NormalizedProduct:
        if "variants" in payload:
            variants = [
                NormalizedVariant(
                    external_variant_id=v["id"],
                    sku=f"{payload['sku']}-{v['size']}",
                    barcode=f"{payload['barcode']}{v['size']}" if payload.get("barcode") else None,
                    options={"size": v["size"]},
                    price=Decimal(str(v["price"])),
                    stock_quantity=v["stock"],
                )
                for v in payload["variants"]
            ]
        else:
            variants = [
                NormalizedVariant(
                    sku=payload["sku"],
                    barcode=payload.get("barcode"),
                    price=Decimal(str(payload["price"])),
                    stock_quantity=payload["stock"],
                )
            ]
        return NormalizedProduct(
            external_id=external_id,
            title=payload["title"],
            description=payload.get("description"),
            brand=payload.get("brand") if self.config.with_brands else None,
            category_path=payload.get("category", []) if self.config.with_categories else [],
            weight_grams=payload.get("weight_g"),
            image_urls=payload.get("images", []),
            store_external_id=payload.get("store"),
            variants=variants,
        )
