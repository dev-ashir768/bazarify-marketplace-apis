from decimal import Decimal

from pydantic import BaseModel


class BrandRef(BaseModel):
    id: str
    name: str
    slug: str


class CategoryRef(BaseModel):
    id: str
    name: str
    slug: str
    path: str


class SearchItem(BaseModel):
    id: str
    slug: str
    title: str
    brand: BrandRef | None = None
    category: CategoryRef | None = None
    min_price: Decimal | None = None
    max_price: Decimal | None = None
    currency: str | None = None
    in_stock: bool = False
    offer_count: int = 0
    rating: float = 0  # confidence-adjusted (ranking)
    rating_avg: float = 0  # plain average (display)
    review_count: int = 0
    image_url: str | None = None
    image_id: str | None = None


class FacetValue(BaseModel):
    value: str
    label: str
    count: int


class PriceRange(BaseModel):
    min: Decimal | None = None
    max: Decimal | None = None


class Facets(BaseModel):
    brands: list[FacetValue] = []
    categories: list[FacetValue] = []
    price: PriceRange = PriceRange()
    in_stock_count: int = 0
    attributes: dict[str, list[FacetValue]] = {}


class SearchResponse(BaseModel):
    items: list[SearchItem]
    total: int
    limit: int
    offset: int
    facets: Facets | None = None
    did_you_mean: str | None = None
    # True when OpenSearch was unavailable and results came from the database fallback
    # (no typo tolerance or facets).
    degraded: bool = False
    # Send back as context.search_id with click events -> search conversion analytics.
    search_id: str | None = None


class SuggestProduct(BaseModel):
    id: str
    slug: str
    title: str
    brand: str | None = None
    image_url: str | None = None


class SuggestResponse(BaseModel):
    products: list[SuggestProduct]
    brands: list[str]
    categories: list[str]
