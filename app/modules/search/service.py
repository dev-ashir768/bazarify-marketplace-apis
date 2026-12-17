"""Search execution + response shaping, with a PostgreSQL fallback if OpenSearch is down."""

from dataclasses import replace
from typing import Any

from opensearchpy import AsyncOpenSearch, NotFoundError, TransportError
from opensearchpy.exceptions import ConnectionError as OSConnectionError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.modules.catalog.models import Category
from app.modules.catalog.repository import CatalogRepository, ProductSort
from app.modules.catalog.service import CatalogService
from app.modules.promotions.service import active_boosts
from app.modules.search.client import products_alias
from app.modules.search.diversify import interleave_round_robin
from app.modules.search.phrases import suggest_phrases
from app.modules.search.query import SearchParams, build_search, build_suggest
from app.modules.search.schemas import (
    CategoryRef,
    Facets,
    FacetValue,
    PriceRange,
    SearchItem,
    SearchResponse,
    SuggestProduct,
    SuggestResponse,
)
from app.modules.storeorder.mix import featured_first, mix_by_store
from app.modules.storeorder.service import Lineup, lineup

log = get_logger(__name__)
UNAVAILABLE = (OSConnectionError, TransportError, NotFoundError, TimeoutError)

_DB_SORT: dict[str, ProductSort] = {
    "relevance": "newest",
    "newest": "newest",
    "price_asc": "price_asc",
    "price_desc": "price_desc",
    "rating": "newest",
    "popularity": "newest",
}


class SearchService:
    def __init__(self, session: AsyncSession, client: AsyncOpenSearch) -> None:
        self.s = session
        self.client = client

    async def search(self, p: SearchParams) -> SearchResponse:
        if p.sort in ("relevance", "popularity") and not p.boosts:
            p = replace(p, boosts=[(b.filter, b.weight) for b in await active_boosts(self.s)])
        if p.boosts and not p.q and p.sort == "popularity":
            # Plain browsing sorts by a field, which ignores boosts; the ranking score keeps the
            # same spirit (popularity is one of its factors) and lets a live promotion lift products.
            p = replace(p, sort="relevance")
        if p.diversify == "category" and _can_diversify(p):
            return await self._diversified_by_category(p)
        return await self._search_once(p)

    async def suggest(self, prefix: str, size: int = 8) -> SuggestResponse:
        try:
            resp = await self.client.search(index=products_alias(), body=build_suggest(prefix, size))
        except UNAVAILABLE:
            return SuggestResponse(products=[], stores=[], categories=[], phrases=[])
        hits = resp["hits"]["hits"]
        phrases = suggest_phrases(prefix, [h["_source"]["title"] for h in hits])
        products = [
            SuggestProduct(
                id=h["_source"]["id"],
                slug=h["_source"]["slug"],
                title=h["_source"]["title"],
                image_url=h["_source"].get("image_url"),
            )
            for h in hits[:size]
        ]
        aggs = resp.get("aggregations", {})
        return SuggestResponse(
            products=products,
            phrases=phrases,
            stores=[b["key"] for b in aggs.get("stores", {}).get("values", {}).get("buckets", [])],
            categories=[c["key"] for c in aggs.get("categories", {}).get("values", {}).get("buckets", [])],
        )

    async def _diversified_by_category(self, p: SearchParams) -> SearchResponse:
        """Round-robin root categories so one hot category cannot fill the first page."""
        roots = list(
            await self.s.scalars(
                select(Category.path).where(Category.parent_id.is_(None)).order_by(Category.name)
            )
        )
        if len(roots) <= 1:
            return await self._search_once(replace(p, diversify=None))

        need = p.offset + p.limit
        buckets: list[list[SearchItem]] = []
        for path in roots:
            page = await self._search_once(
                replace(p, category=path, offset=0, limit=need, with_facets=False, diversify=None)
            )
            buckets.append(page.items)

        items = interleave_round_robin(buckets, p.offset, p.limit)
        # Facets + total from the undiversified browse (same filters, all categories).
        base = await self._search_once(replace(p, diversify=None, limit=1, offset=0))
        return SearchResponse(
            items=items,
            total=base.total,
            limit=p.limit,
            offset=p.offset,
            facets=base.facets if p.with_facets else None,
            degraded=base.degraded,
        )

    async def _search_once(self, p: SearchParams) -> SearchResponse:
        if _mixable(p) and (lead := await lineup(self.s)).order:
            return await self._mixed(p, lead)
        return await self._plain(p)

    async def _mixed(self, p: SearchParams, lead: Lineup) -> SearchResponse:
        """Browse lists: the admin's stores lead, a few products each per round (see storeorder.mix)."""
        if p.offset >= MIX_WINDOW:
            return await self._plain(p)
        wide = await self._plain(replace(p, offset=0, limit=MIX_WINDOW), keep_stores=True)
        items = list(wide.items)
        featured = [pid for slug in lead.order for pid in lead.featured.get(slug, [])]
        have = {i.id for i in items}
        if missing := [pid for pid in featured if pid not in have]:
            # featured products outside the top window still lead (same category etc. filters apply)
            extra = await self._plain(
                replace(p, offset=0, limit=len(missing), only={"terms": {"id": missing}}, boosts=[]),
                keep_stores=True,
            )
            items.extend(extra.items)
        entries = featured_first([(i, i.stores) for i in items], featured, key=lambda i: i.id)
        mixed = mix_by_store(entries, lead.order)
        for item in items:
            item.stores = []  # internal: not part of the public response
        return wide.model_copy(
            update={"items": mixed[p.offset : p.offset + p.limit], "limit": p.limit, "offset": p.offset}
        )

    async def _plain(self, p: SearchParams, keep_stores: bool = False) -> SearchResponse:
        body = build_search(p)
        try:
            resp = await self.client.search(index=products_alias(), body=body)
        except UNAVAILABLE as exc:
            log.warning("search_unavailable_fallback", error=type(exc).__name__)
            return await self._db_fallback(p)
        hits = resp["hits"]
        items = [SearchItem.model_validate(h["_source"]) for h in hits["hits"]]
        if not keep_stores:
            for item in items:
                item.stores = []
        facets = await self._facets(resp.get("aggregations"), p) if p.with_facets else None
        suggestion = None
        if p.q and hits["total"]["value"] < 3:  # few/no results: offer a spelling correction
            options = resp.get("suggest", {}).get("did_you_mean", [{}])[0].get("options", [])
            if options and options[0]["text"].lower() != (p.q or "").lower():
                suggestion = options[0]["text"]
        return SearchResponse(
            items=items,
            total=hits["total"]["value"],
            limit=p.limit,
            offset=p.offset,
            facets=facets,
            did_you_mean=suggestion,
        )

    async def _facets(self, aggs: dict[str, Any] | None, p: SearchParams) -> Facets:
        if not aggs:
            return Facets()
        cat_buckets = aggs["categories"]["values"]["buckets"]
        paths = [c["key"] for c in cat_buckets]
        names = (
            {c.path: c.name for c in await self.s.scalars(select(Category).where(Category.path.in_(paths)))}
            if paths
            else {}
        )
        categories = [
            FacetValue(value=c["key"], label=names.get(c["key"], c["key"]), count=c["doc_count"])
            for c in cat_buckets
        ]
        attributes: dict[str, list[FacetValue]] = {}
        for name_bucket in aggs["attrs"]["nested"]["names"]["buckets"]:
            attributes[name_bucket["key"]] = [
                FacetValue(value=v["key"], label=v["key"], count=v["doc_count"])
                for v in name_bucket["values"]["buckets"]
            ]
        for name in p.attrs:  # selected attributes: counts that ignore their own selection
            agg = aggs.get(f"attr__{name}")
            if agg:
                attributes[name] = [
                    FacetValue(value=v["key"], label=v["key"], count=v["doc_count"])
                    for v in agg["nested"]["only"]["values"]["buckets"]
                ]
        price = aggs["price"]
        return Facets(
            categories=categories,
            price=PriceRange(min=price["min"]["value"], max=price["max"]["value"]),
            in_stock_count=aggs["in_stock"]["doc_count"],
            attributes=attributes,
        )

    async def _db_fallback(self, p: SearchParams) -> SearchResponse:
        if p.diversify == "category" and _can_diversify(p):
            roots = list(
                await self.s.scalars(
                    select(Category.path).where(Category.parent_id.is_(None)).order_by(Category.name)
                )
            )
            if len(roots) > 1:
                need = p.offset + p.limit
                buckets: list[list[SearchItem]] = []
                for path in roots:
                    buckets.append(
                        (
                            await self._db_fallback(
                                replace(
                                    p, category=path, offset=0, limit=need, diversify=None, with_facets=False
                                )
                            )
                        ).items
                    )
                items = interleave_round_robin(buckets, p.offset, p.limit)
                base = await self._db_fallback(replace(p, diversify=None, limit=1, offset=0))
                return SearchResponse(
                    items=items,
                    total=base.total,
                    limit=p.limit,
                    offset=p.offset,
                    facets=None,
                    degraded=True,
                )

        page = await CatalogService(CatalogRepository(self.s)).list_public(
            q=p.q,
            category=p.category,
            min_price=p.min_price,
            max_price=p.max_price,
            in_stock=p.in_stock,
            sort=_DB_SORT[p.sort],
            limit=p.limit,
            offset=p.offset,
        )
        items = [
            SearchItem(
                id=str(i.id),
                slug=i.slug,
                title=i.title,
                category=(
                    CategoryRef(
                        id=str(i.category.id),
                        name=i.category.name,
                        slug=i.category.slug,
                        path=i.category.path,
                    )
                    if i.category
                    else None
                ),
                min_price=i.min_price,
                max_price=i.max_price,
                currency=i.currency,
                in_stock=i.in_stock,
                offer_count=i.offer_count,
                image_url=i.image_url,
                image_id=str(i.image.id) if i.image else None,
            )
            for i in page.items
        ]
        return SearchResponse(items=items, total=page.total, limit=p.limit, offset=p.offset, degraded=True)


MIX_WINDOW = 600


def _mixable(p: SearchParams) -> bool:
    """Plain browsing (no text query, no single-store view) sorted by relevance/popularity."""
    return not p.q and not p.store and not p.only and p.sort in ("relevance", "popularity")


def _can_diversify(p: SearchParams) -> bool:
    return not p.category and not p.q and not p.store
