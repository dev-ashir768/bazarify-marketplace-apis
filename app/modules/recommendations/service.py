"""Recommendation strategies (SRS 12). Every strategy returns ordered product ids of public,
active, in-stock products (a shopper can't act on a pick they can't buy), then items are shaped
like catalog listings. Wishlist and recently viewed reuse `to_items` without the stock rule.

similar       content-based: OpenSearch more_like_this on title/store/category (DB fallback)
related       collaborative: precomputed "also viewed" (filled up with similar)
trending      engagement spike vs. the product's own baseline (fallback: popular)
popular       30-day weighted engagement (fallback: ranking score)
recently      per user / anonymous session
personalized  related-to-your-history + your top categories/stores, weighted by ranking score;
              cold start -> trending + popular
"""

import uuid
from collections import Counter, defaultdict
from collections.abc import Sequence
from typing import Any

from opensearchpy import AsyncOpenSearch
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.modules.catalog.models import Category, Product, ProductStatus
from app.modules.catalog.repository import CatalogRepository
from app.modules.catalog.schemas import ProductListItem
from app.modules.catalog.service import CatalogService
from app.modules.ranking.models import ProductRanking
from app.modules.recommendations.models import RecommendationResult
from app.modules.search.client import products_alias
from app.modules.search.service import UNAVAILABLE
from app.modules.tracking.models import ProductStats, Wishlist
from app.modules.tracking.service import TrackingService

log = get_logger(__name__)
PUBLIC = (ProductStatus.ACTIVE,)


class RecommendationService:
    def __init__(self, session: AsyncSession, search: AsyncOpenSearch) -> None:
        self.s = session
        self.search = search

    async def to_items(
        self, ids: Sequence[uuid.UUID], limit: int, *, in_stock_only: bool = False
    ) -> list[ProductListItem]:
        ordered = list(dict.fromkeys(ids))
        query = select(Product).where(Product.id.in_(ordered), Product.status.in_(PUBLIC))
        if in_stock_only:
            query = query.where(Product.in_stock.is_(True))
        products = {p.id: p for p in await self.s.scalars(query)}
        chosen = [products[pid] for pid in ordered if pid in products][:limit]
        return await CatalogService(CatalogRepository(self.s))._list_items(chosen, ProductListItem)

    async def _category_filter(self, category: str | None) -> list[uuid.UUID] | None:
        if not category:
            return None
        path = category.strip("/")
        rows = await self.s.scalars(
            select(Category.id).where((Category.path == path) | Category.path.startswith(path + "/"))
        )
        return list(rows)

    async def _top_by(
        self, model: Any, column: Any, category: str | None, limit: int, exclude: set[uuid.UUID]
    ) -> list[uuid.UUID]:
        """Public products with a positive `column` value, highest first."""
        cats = await self._category_filter(category)
        q = (
            select(Product.id)
            .join(model, model.product_id == Product.id)
            .where(Product.status.in_(PUBLIC), Product.in_stock.is_(True), column > 0)
            .order_by(column.desc(), Product.id)
            .limit(limit + len(exclude))
        )
        if cats is not None:
            q = q.where(Product.category_id.in_(cats))
        return [p for p in await self.s.scalars(q) if p not in exclude][:limit]

    # Strategies ------------------------------------------------------------------
    async def popular(
        self, category: str | None, limit: int, exclude: set[uuid.UUID] | None = None
    ) -> list[uuid.UUID]:
        exclude = exclude or set()
        ids = await self._top_by(ProductStats, ProductStats.popularity_score, category, limit, exclude)
        if len(ids) < limit:  # not enough engagement data yet -> best ranked
            ids += [
                p
                for p in await self._top_by(
                    ProductRanking, ProductRanking.score, category, limit, exclude | set(ids)
                )
                if p not in ids
            ]
        return ids[:limit]

    async def trending(self, category: str | None, limit: int) -> list[uuid.UUID]:
        ids = await self._top_by(ProductStats, ProductStats.trending_score, category, limit, set())
        if len(ids) < limit:
            ids += [p for p in await self.popular(category, limit, set(ids)) if p not in ids]
        return ids[:limit]

    async def similar(self, product_id: uuid.UUID, limit: int) -> list[uuid.UUID]:
        body = {
            "size": limit,
            "_source": False,
            "query": {
                "bool": {
                    "must": [
                        {
                            "more_like_this": {
                                "fields": ["title", "store_names", "category.names", "description"],
                                "like": [{"_index": products_alias(), "_id": str(product_id)}],
                                "min_term_freq": 1,
                                "min_doc_freq": 1,
                                "max_query_terms": 25,
                            }
                        }
                    ],
                    "filter": [{"term": {"in_stock": True}}],
                }
            },
        }
        try:
            resp = await self.search.search(index=products_alias(), body=body)
            ids = [uuid.UUID(h["_id"]) for h in resp["hits"]["hits"] if h["_id"] != str(product_id)]
            if ids:
                return ids
        except UNAVAILABLE as exc:
            log.warning("similar_fallback_db", error=type(exc).__name__)
        product = await self.s.get(Product, product_id)
        if not product or not product.category_id:
            return []
        rows = await self.s.scalars(
            select(Product.id)
            .outerjoin(ProductRanking, ProductRanking.product_id == Product.id)
            .where(
                Product.category_id == product.category_id,
                Product.id != product_id,
                Product.status.in_(PUBLIC),
                Product.in_stock.is_(True),
            )
            .order_by(ProductRanking.score.desc().nulls_last(), Product.id)
            .limit(limit)
        )
        return list(rows)

    async def related(self, product_id: uuid.UUID, limit: int) -> list[uuid.UUID]:
        rows = await self.s.scalars(
            select(RecommendationResult.related_product_id)
            .where(RecommendationResult.product_id == product_id, RecommendationResult.kind == "related")
            .order_by(RecommendationResult.score.desc())
            .limit(limit * 2)  # some pairs may be out of stock; to_items drops those
        )
        ids = list(rows)
        if len(ids) < limit * 2:
            ids += [p for p in await self.similar(product_id, limit) if p not in ids and p != product_id]
        return ids[: limit * 2]

    @staticmethod
    def _note(signals: dict[uuid.UUID, dict[str, Any]], pid: uuid.UUID, **fields: Any) -> None:
        bucket = signals.setdefault(pid, {})
        if "related_to" in fields:
            prev = list(bucket.get("related_to") or [])
            for x in fields.pop("related_to"):
                sx = str(x)
                if sx not in prev:
                    prev.append(sx)
            bucket["related_to"] = prev
        bucket.update({k: v for k, v in fields.items() if v is not None})

    async def personalized(
        self, user_id: uuid.UUID | None, owner: str | None, limit: int
    ) -> tuple[list[uuid.UUID], str]:
        ids, kind, _ = await self.personalized_preview(user_id, owner, limit)
        return ids, kind

    async def personalized_preview(
        self, user_id: uuid.UUID | None, owner: str | None, limit: int
    ) -> tuple[list[uuid.UUID], str, dict[uuid.UUID, dict[str, Any]]]:
        """Same as personalized, plus per-product attribution for admin preview."""
        signals: dict[uuid.UUID, dict[str, Any]] = {}
        history = await TrackingService(self.s).recently_viewed(owner, 20)
        if user_id:
            history += list(
                await self.s.scalars(select(Wishlist.product_id).where(Wishlist.user_id == user_id).limit(20))
            )
        seen = set(history)
        if not history:
            trending = await self.trending(None, limit)
            for pid in trending:
                self._note(signals, pid, fallback="trending")
            exclude = set(trending)
            popular_fill = [p for p in await self.popular(None, limit, exclude) if p not in exclude]
            for pid in popular_fill:
                self._note(signals, pid, fallback="popular")
            return trending + popular_fill, "cold_start", signals

        # 1) Collaborative: products related to what you looked at, recent items weigh more.
        scores: defaultdict[uuid.UUID, float] = defaultdict(float)
        recent = history[:10]
        for rank, pid in enumerate(recent):
            weight = 1.0 / (1 + rank)
            for rel in await self.s.execute(
                select(RecommendationResult.related_product_id, RecommendationResult.score).where(
                    RecommendationResult.product_id == pid, RecommendationResult.kind == "related"
                )
            ):
                if rel[0] not in seen:
                    scores[rel[0]] += weight * float(rel[1])
                    self._note(signals, rel[0], related_to=[pid])

        # 2) Content affinity: your most viewed categories, best-ranked products there.
        cats = Counter(
            c
            for c in await self.s.scalars(select(Product.category_id).where(Product.id.in_(history)))
            if c is not None
        )
        top_cats = [c for c, _ in cats.most_common(3)]
        if top_cats:
            rows = await self.s.execute(
                select(Product.id, Product.category_id, ProductRanking.score)
                .outerjoin(ProductRanking, ProductRanking.product_id == Product.id)
                .where(
                    Product.category_id.in_(top_cats),
                    Product.status.in_(PUBLIC),
                    Product.in_stock.is_(True),
                    Product.id.not_in(seen),
                )
                .order_by(ProductRanking.score.desc().nulls_last())
                .limit(limit * 3)
            )
            total = sum(cats.values())
            for pid, cat, rank_score in rows:
                if cat is None:
                    continue
                scores[pid] += 0.5 * (cats[cat] / total) + 0.3 * float(rank_score or 0)
                self._note(signals, pid, category_affinity=str(cat), rank_score=float(rank_score or 0))

        ids = [p for p, _ in sorted(scores.items(), key=lambda kv: kv[1], reverse=True)[: limit * 2]]
        if len(ids) < limit:
            for p in await self.popular(None, limit, seen | set(ids)):
                if p not in ids:
                    ids.append(p)
                    self._note(signals, p, fallback="popular")
        return ids, "personalized", signals
