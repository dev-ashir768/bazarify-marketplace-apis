"""Mock provider for local development and tests. Generates deterministic fake products.

Not a real provider: real adapters must follow the provider's actual API documentation.

Two mock providers with the same `catalog_seed` describe the *same* real-world products
(same barcodes/brands), which lets you exercise duplicate detection across providers.
"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field

from app.modules.providers.adapters.base import ProductPage, ProviderAdapter, RawProduct
from app.modules.providers.adapters.registry import register_adapter
from app.modules.providers.normalized import NormalizedProduct, NormalizedVariant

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


@register_adapter("mock")
class MockAdapter(ProviderAdapter):
    config_model = MockConfig
    supports_incremental = True
    config: MockConfig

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
            brand=payload.get("brand"),
            category_path=payload.get("category", []),
            weight_grams=payload.get("weight_g"),
            image_urls=payload.get("images", []),
            variants=variants,
        )
