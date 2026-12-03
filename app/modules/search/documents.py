"""Builds search documents from PostgreSQL (source of truth), in batches."""

import uuid
from collections import defaultdict
from collections.abc import Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.text import normalize_code
from app.modules.catalog.models import (
    Brand,
    Category,
    Product,
    ProductOffer,
    ProductStatus,
    ProductVariant,
)
from app.modules.images.schemas import media_url
from app.modules.images.service import product_galleries
from app.modules.ranking.models import ProductRanking
from app.modules.reviews.models import RatingAggregate
from app.modules.stores.models import Store
from app.modules.tracking.models import ProductStats

SEARCHABLE_STATUSES = (ProductStatus.ACTIVE,)
LISTING_VARIANT = "medium"


def _ancestors(path: str) -> list[str]:
    parts = path.split("/")
    return ["/".join(parts[: i + 1]) for i in range(len(parts))]


async def build_documents(
    session: AsyncSession, product_ids: Sequence[uuid.UUID]
) -> tuple[list[dict[str, Any]], list[uuid.UUID]]:
    """Returns (documents to index, product ids to remove from the index)."""
    ids = list(dict.fromkeys(product_ids))
    if not ids:
        return [], []
    products = {p.id: p for p in await session.scalars(select(Product).where(Product.id.in_(ids)))}
    searchable = [p for p in products.values() if p.status in SEARCHABLE_STATUSES]
    remove = [pid for pid in ids if pid not in {p.id for p in searchable}]
    if not searchable:
        return [], remove
    sids = [p.id for p in searchable]

    brand_ids = {p.brand_id for p in searchable if p.brand_id}
    brands = {b.id: b for b in await session.scalars(select(Brand).where(Brand.id.in_(brand_ids)))}
    cat_ids = {p.category_id for p in searchable if p.category_id}
    cats = {c.id: c for c in await session.scalars(select(Category).where(Category.id.in_(cat_ids)))}
    all_paths = {a for c in cats.values() for a in _ancestors(c.path)}
    names_by_path = {
        c.path: c.name for c in await session.scalars(select(Category).where(Category.path.in_(all_paths)))
    }

    codes: dict[uuid.UUID, set[str]] = defaultdict(set)
    options: dict[uuid.UUID, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for v in await session.scalars(select(ProductVariant).where(ProductVariant.product_id.in_(sids))):
        for code in (v.sku, v.barcode):
            if c := normalize_code(code):
                codes[v.product_id].add(c)
        for k, val in (v.options or {}).items():
            options[v.product_id][str(k).lower()].add(str(val))

    providers: dict[uuid.UUID, set[str]] = defaultdict(set)
    stores: dict[uuid.UUID, set[str]] = defaultdict(set)
    for pid, slug in await session.execute(
        select(ProductVariant.product_id, Store.slug)
        .join(ProductOffer, ProductOffer.variant_id == ProductVariant.id)
        .join(Store, Store.id == ProductOffer.store_id)
        .where(ProductVariant.product_id.in_(sids), ProductOffer.is_active.is_(True))
    ):
        stores[pid].add(slug)
    first_offer_image: dict[uuid.UUID, str] = {}
    offer_rows = await session.execute(
        select(
            ProductVariant.product_id,
            ProductOffer.provider_id,
            ProductOffer.provider_sku,
            ProductOffer.image_urls,
        )
        .join(ProductOffer, ProductOffer.variant_id == ProductVariant.id)
        .where(ProductVariant.product_id.in_(sids), ProductOffer.is_active.is_(True))
    )
    for pid, provider_id, provider_sku, image_urls in offer_rows:
        providers[pid].add(str(provider_id))
        if c := normalize_code(provider_sku):
            codes[pid].add(c)
        if image_urls and pid not in first_offer_image:
            first_offer_image[pid] = image_urls[0]

    galleries = await product_galleries(session, sids)
    ranks = {
        r.product_id: r.score
        for r in await session.scalars(select(ProductRanking).where(ProductRanking.product_id.in_(sids)))
    }
    pop = {
        st.product_id: st.popularity_score
        for st in await session.scalars(select(ProductStats).where(ProductStats.product_id.in_(sids)))
    }
    ratings = {
        a.product_id: a
        for a in await session.scalars(select(RatingAggregate).where(RatingAggregate.product_id.in_(sids)))
    }

    docs: list[dict[str, Any]] = []
    for p in searchable:
        brand = brands.get(p.brand_id) if p.brand_id else None
        cat = cats.get(p.category_id) if p.category_id else None
        attrs: dict[str, set[str]] = defaultdict(set)
        for k, val in (p.attributes or {}).items():
            attrs[str(k).lower()].add(str(val))
        for k, vals in options[p.id].items():
            attrs[k] |= vals
        gallery = galleries.get(p.id) or []
        primary = gallery[0] if gallery else None
        docs.append(
            {
                "id": str(p.id),
                "slug": p.slug,
                "title": p.title,
                "description": p.description,
                "brand": {"id": str(brand.id), "name": brand.name, "slug": brand.slug} if brand else None,
                "category": (
                    {
                        "id": str(cat.id),
                        "name": cat.name,
                        "slug": cat.slug,
                        "path": cat.path,
                        "ancestors": _ancestors(cat.path),
                        "names": [names_by_path.get(a, "") for a in _ancestors(cat.path)],
                    }
                    if cat
                    else None
                ),
                "codes": sorted(c.lower() for c in codes[p.id]),
                "attrs": [{"name": k, "value": v} for k, vals in sorted(attrs.items()) for v in sorted(vals)],
                "min_price": float(p.min_price) if p.min_price is not None else None,
                "max_price": float(p.max_price) if p.max_price is not None else None,
                "currency": p.currency,
                "in_stock": p.in_stock,
                "offer_count": p.offer_count,
                "provider_ids": sorted(providers[p.id]),
                "stores": sorted(stores[p.id]),
                # Ranking/sorting uses the confidence-adjusted score so 1 five-star review can't
                # outrank hundreds of good ones; the plain average is shown to customers.
                "rating": ratings[p.id].rating_adjusted if p.id in ratings else 0.0,
                "rating_avg": ratings[p.id].rating_avg if p.id in ratings else 0.0,
                "review_count": ratings[p.id].review_count if p.id in ratings else 0,
                "popularity": pop.get(p.id, 0.0),
                "rank_score": ranks.get(p.id, 0.0),
                "image_id": str(primary.id) if primary else None,
                "image_url": media_url(primary.id, LISTING_VARIANT)
                if primary
                else first_offer_image.get(p.id),
                "created_at": p.created_at.isoformat(),
                "updated_at": p.updated_at.isoformat(),
            }
        )
    return docs, remove
