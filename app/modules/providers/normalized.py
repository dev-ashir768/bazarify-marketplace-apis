"""The provider-neutral product shape every adapter must produce from its raw payload.

This is the only contract between provider-specific code and the catalog. Validation here
rejects malformed adapter output before it reaches the catalog.
"""

import enum
from decimal import Decimal

from pydantic import BaseModel, Field, HttpUrl, field_validator, model_validator


class StockStatus(enum.StrEnum):
    IN_STOCK = "in_stock"
    OUT_OF_STOCK = "out_of_stock"
    UNKNOWN = "unknown"
    DISCONTINUED = "discontinued"


class StockLocation(BaseModel):
    """A vendor warehouse holding this variant (kept on the offer; used when placing orders)."""

    location_id: int
    name: str | None = Field(default=None, max_length=200)
    quantity: int | None = None  # negative/None = not tracked
    is_default: bool = False


class NormalizedVariant(BaseModel):
    # Use "" when the provider has no variant concept (single-variant product).
    external_variant_id: str = ""
    sku: str | None = Field(default=None, max_length=100)
    barcode: str | None = Field(default=None, max_length=64)  # EAN/UPC/GTIN
    title: str | None = Field(default=None, max_length=300)
    options: dict[str, str] = Field(default_factory=dict)  # {"size": "M", "color": "Red"}

    price: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    compare_at_price: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    currency: str = Field(default="PKR", min_length=3, max_length=3)
    stock_quantity: int | None = Field(default=None, ge=0)
    stock_status: StockStatus | None = None  # derived from quantity when omitted
    locations: list[StockLocation] = Field(default_factory=list)

    @field_validator("barcode", "sku")
    @classmethod
    def _strip(cls, v: str | None) -> str | None:
        v = (v or "").strip()
        return v or None

    @model_validator(mode="after")
    def _derive_status(self) -> "NormalizedVariant":
        if self.stock_status is None:
            if self.stock_quantity is None:
                self.stock_status = StockStatus.UNKNOWN
            else:
                self.stock_status = (
                    StockStatus.IN_STOCK if self.stock_quantity > 0 else StockStatus.OUT_OF_STOCK
                )
        return self


class NormalizedProduct(BaseModel):
    external_id: str
    title: str = Field(min_length=1, max_length=300)
    description: str | None = None
    brand: str | None = Field(default=None, max_length=150)
    # Root -> leaf, e.g. ["Electronics", "Audio", "Headphones"]
    category_path: list[str] = Field(default_factory=list, max_length=6)
    attributes: dict[str, str] = Field(default_factory=dict)
    specifications: dict[str, str] = Field(default_factory=dict)
    weight_grams: int | None = Field(default=None, ge=0)
    dimensions_cm: dict[str, float] | None = None  # {"length":..,"width":..,"height":..}
    image_urls: list[HttpUrl] = Field(default_factory=list)
    store_external_id: str | None = None
    variants: list[NormalizedVariant] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_variant_ids(self) -> "NormalizedProduct":
        ids = [v.external_variant_id for v in self.variants]
        if len(ids) != len(set(ids)):
            raise ValueError("variants must have unique external_variant_id")
        return self


class NormalizedStore(BaseModel):
    """A seller/storefront inside a provider (for providers that host several stores)."""

    external_id: str = Field(min_length=1, max_length=255)
    name: str = Field(min_length=1, max_length=200)
    city: str | None = Field(default=None, max_length=80)
    description: str | None = Field(default=None, max_length=2000)
    logo_url: HttpUrl | None = None
