import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.modules.catalog.models import MatchStatus, ProductStatus
from app.modules.images.schemas import ImageOut
from app.modules.providers.normalized import StockStatus


class _ORM(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    @classmethod
    def from_orm_with[S: "_ORM"](cls: type[S], obj: Any, **extra: Any) -> S:
        """Validate from an ORM object, supplying fields the object doesn't have."""
        data = {k: getattr(obj, k) for k in cls.model_fields if k not in extra and hasattr(obj, k)}
        return cls.model_validate({**data, **extra})


class CategoryOut(_ORM):
    id: uuid.UUID
    parent_id: uuid.UUID | None
    name: str
    slug: str
    path: str


class CategoryWithCount(CategoryOut):
    """Public category: `product_count` = visible products in it and in its subcategories."""

    product_count: int = 0


class ProductListItem(_ORM):
    id: uuid.UUID
    slug: str
    title: str
    category: CategoryOut | None = None
    min_price: Decimal | None
    max_price: Decimal | None
    currency: str | None
    in_stock: bool
    offer_count: int
    image_url: str | None = None  # listing-size URL (optimized when available)
    image: ImageOut | None = None
    rating_avg: float = 0
    review_count: int = 0


class ProviderRef(_ORM):
    id: uuid.UUID
    name: str


class StoreRef(_ORM):
    id: uuid.UUID
    slug: str
    name: str
    city: str | None


class OfferOut(_ORM):
    id: uuid.UUID
    variant_id: uuid.UUID
    provider: ProviderRef
    store: StoreRef | None = None  # "sold by" (providers that host several stores)
    price: Decimal | None
    compare_at_price: Decimal | None
    currency: str
    stock_status: StockStatus
    is_active: bool
    price_updated_at: datetime | None
    inventory_updated_at: datetime | None


class VariantOut(_ORM):
    id: uuid.UUID
    title: str | None
    sku: str | None
    options: dict[str, Any]


class ProductDetail(ProductListItem):
    description: str | None
    attributes: dict[str, Any]
    specifications: dict[str, Any]
    weight_grams: int | None
    dimensions_cm: dict[str, Any] | None
    variants: list[VariantOut]
    images: list[ImageOut] = []
    offers: list[OfferOut] = []


class Page[T](BaseModel):
    items: list[T]
    total: int
    limit: int
    offset: int


# Admin --------------------------------------------------------------------
class AdminProductItem(ProductListItem):
    status: ProductStatus
    locked_fields: list[str]
    content_provider_id: uuid.UUID | None
    merged_into_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


class AdminProductDetail(ProductDetail):
    """Any status (hidden/inactive too), every offer (active or not) and the admin fields."""

    status: ProductStatus
    locked_fields: list[str]
    content_provider_id: uuid.UUID | None
    merged_into_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


class ProductAdminUpdate(BaseModel):
    """Every content field set here becomes locked: provider sync will no longer overwrite it."""

    title: str | None = Field(default=None, min_length=1, max_length=300)
    description: str | None = None
    category_id: uuid.UUID | None = None
    attributes: dict[str, str] | None = None
    specifications: dict[str, str] | None = None
    weight_grams: int | None = Field(default=None, ge=0)
    hidden: bool | None = None
    unlock_fields: list[str] = Field(default_factory=list)


class OfferMappingOut(_ORM):
    id: uuid.UUID
    product_id: uuid.UUID
    variant_id: uuid.UUID
    provider_id: uuid.UUID
    raw_product_id: uuid.UUID
    external_product_id: str
    external_variant_id: str
    provider_sku: str | None
    store_external_id: str | None
    price: Decimal | None
    currency: str
    stock_quantity: int | None
    stock_status: StockStatus
    is_active: bool
    last_synced_at: datetime


class PricePoint(_ORM):
    price: Decimal | None
    compare_at_price: Decimal | None
    currency: str
    recorded_at: datetime


class StockPoint(_ORM):
    stock_quantity: int | None
    stock_status: StockStatus
    recorded_at: datetime


class OfferHistoryOut(BaseModel):
    prices: list[PricePoint]
    inventory: list[StockPoint]


class MatchCandidateOut(_ORM):
    id: uuid.UUID
    offer_id: uuid.UUID
    target_variant_id: uuid.UUID
    confidence: float
    reasons: dict[str, Any]
    status: MatchStatus
    reviewed_by: uuid.UUID | None
    reviewed_at: datetime | None
    created_at: datetime


class MatchCandidateDetail(MatchCandidateOut):
    source_product: ProductListItem
    target_product: ProductListItem
