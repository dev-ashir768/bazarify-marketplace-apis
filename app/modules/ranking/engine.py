"""Computes product ranking scores in batches.

Inputs come from one SQL query per batch (ratings, engagement stats, price position within the
category, best usable image). The rule for a product is the most specific active rule for its
category or nearest ancestor category, falling back to the default rule.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import bindparam, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.modules.catalog.models import Category, Product, ProductStatus
from app.modules.ranking.factors import DEFAULT_WEIGHTS, FactorInputs, compute_factors, weighted_score
from app.modules.ranking.ml import Blend, active_blend
from app.modules.ranking.models import (
    DEFAULT_SCOPE,
    ModelVersion,
    ProductRanking,
    ProductRankingHistory,
    RankingRule,
)
from app.modules.tracking.models import ProductStats

log = get_logger(__name__)

ALGORITHM_VERSION = "rules-v1"
HISTORY_MIN_DELTA = 0.01
BATCH = 1000

INPUTS_SQL = text(
    """
    SELECT p.id, p.in_stock, p.offer_count, p.created_at, c.path AS category_path,
           coalesce(ra.rating_adjusted, 0) AS rating_adjusted, coalesce(ra.review_count, 0) AS review_count,
           coalesce(ps.popularity_score, 0) AS popularity_score,
           coalesce(ps.purchases_30d, 0) AS purchases_30d,
           coalesce(ps.views_30d, 0) AS views_30d, coalesce(ps.clicks_30d, 0) AS clicks_30d,
           coalesce(ps.carts_30d, 0) AS carts_30d, coalesce(ps.wishlist_adds_30d, 0) AS wishlist_30d,
           pr.price_pct, rp.rating_pct, rp.review_pct, img.quality_status AS image_status
    FROM products p
    LEFT JOIN categories c ON c.id = p.category_id
    LEFT JOIN rating_aggregates ra ON ra.product_id = p.id
    LEFT JOIN product_stats ps ON ps.product_id = p.id
    LEFT JOIN (
        SELECT id, CASE WHEN count(*) OVER (PARTITION BY category_id) > 1
                        THEN percent_rank() OVER (PARTITION BY category_id ORDER BY min_price)
                   END AS price_pct
        FROM products
        WHERE status = 'active' AND min_price IS NOT NULL
          AND category_id IN (SELECT category_id FROM products WHERE id IN :ids)
    ) pr ON pr.id = p.id
    LEFT JOIN (
        SELECT p2.id,
               CASE WHEN count(*) OVER (PARTITION BY p2.category_id) > 1
                    THEN percent_rank() OVER (
                        PARTITION BY p2.category_id
                        ORDER BY coalesce(ra2.rating_adjusted, 0) DESC
                    )
               END AS rating_pct,
               CASE WHEN count(*) OVER (PARTITION BY p2.category_id) > 1
                    THEN percent_rank() OVER (
                        PARTITION BY p2.category_id
                        ORDER BY coalesce(ra2.review_count, 0) DESC
                    )
               END AS review_pct
        FROM products p2
        LEFT JOIN rating_aggregates ra2 ON ra2.product_id = p2.id
        WHERE p2.status = 'active'
          AND p2.category_id IN (SELECT category_id FROM products WHERE id IN :ids)
    ) rp ON rp.id = p.id
    LEFT JOIN LATERAL (
        SELECT quality_status FROM product_images i
        WHERE i.product_id = p.id AND i.is_active AND i.duplicate_of_id IS NULL
          AND i.quality_status NOT IN ('invalid', 'inaccessible', 'processing_failed')
        ORDER BY i.is_primary DESC, i.sort_order LIMIT 1
    ) img ON true
    WHERE p.id IN :ids AND p.status = 'active'
    """
).bindparams(bindparam("ids", expanding=True))


@dataclass(slots=True)
class _Rule:
    id: uuid.UUID | None
    path: str | None  # None = default
    weights: dict[str, float]


def _image_quality(status: str | None) -> str:
    if status == "approved":
        return "approved"
    return "degraded" if status else "none"


class RankingEngine:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session
        self._rules: list[_Rule] | None = None
        self._blend: Blend | bool | None = False  # False = not loaded yet

    async def _load_rules(self) -> list[_Rule]:
        if self._rules is None:
            rows = await self.s.execute(
                select(RankingRule, Category.path)
                .outerjoin(Category, Category.id == RankingRule.category_id)
                .where(RankingRule.is_active.is_(True))
            )
            rules = [
                _Rule(r.id, path if r.scope_key != DEFAULT_SCOPE else None, r.weights) for r, path in rows
            ]
            if not any(r.path is None for r in rules):
                rules.append(_Rule(None, None, DEFAULT_WEIGHTS))
            self._rules = rules
        return self._rules

    def _rule_for(self, rules: list[_Rule], category_path: str | None) -> _Rule:
        best: _Rule | None = None
        for r in rules:
            if (
                r.path
                and category_path
                and (category_path == r.path or category_path.startswith(r.path + "/"))
            ):
                if best is None or len(r.path) > len(best.path or ""):
                    best = r
        return best or next(r for r in rules if r.path is None)

    async def compute(self, product_ids: Sequence[uuid.UUID]) -> list[uuid.UUID]:
        """Score the given products; returns ids whose score changed (to reindex)."""
        ids = list(dict.fromkeys(product_ids))
        if not ids:
            return []
        rules = await self._load_rules()
        if self._blend is False:
            self._blend = await active_blend(self.s)
        blend = self._blend if isinstance(self._blend, Blend) else None
        maxes = (
            await self.s.execute(
                select(
                    func.coalesce(func.max(ProductStats.popularity_score), 0),
                    func.coalesce(func.max(ProductStats.purchases_30d), 0),
                )
            )
        ).one()
        now: datetime = (await self.s.execute(select(func.now()))).scalar_one()
        previous = {
            pid: score
            for pid, score in await self.s.execute(
                select(ProductRanking.product_id, ProductRanking.score).where(
                    ProductRanking.product_id.in_(ids)
                )
            )
        }
        changed: list[uuid.UUID] = []
        rows: list[dict[str, Any]] = []
        history: list[dict[str, Any]] = []
        for r in (await self.s.execute(INPUTS_SQL, {"ids": ids})).mappings():
            inputs = FactorInputs(
                rating_adjusted=float(r["rating_adjusted"]),
                review_count=int(r["review_count"]),
                popularity_score=float(r["popularity_score"]),
                max_popularity=float(maxes[0]),
                purchases_30d=int(r["purchases_30d"]),
                max_purchases=int(maxes[1]),
                price_percentile=float(r["price_pct"]) if r["price_pct"] is not None else None,
                rating_percentile=float(r["rating_pct"]) if r["rating_pct"] is not None else None,
                review_percentile=float(r["review_pct"]) if r["review_pct"] is not None else None,
                in_stock=bool(r["in_stock"]),
                offer_count=int(r["offer_count"]),
                image_quality=_image_quality(r["image_status"]),
                views_30d=int(r["views_30d"]),
                clicks_30d=int(r["clicks_30d"]),
                carts_30d=int(r["carts_30d"]),
                wishlist_30d=int(r["wishlist_30d"]),
                age_days=(now - r["created_at"]).total_seconds() / 86400,
            )
            rule = self._rule_for(rules, r["category_path"])
            factors = compute_factors(inputs)
            score, contributions = weighted_score(factors, rule.weights)
            if blend is not None:  # learned signal blended in (rules keep >= 50% of the weight)
                p = blend.model.predict(factors)
                ml_score = blend.model.score(p)
                keep = 1 - blend.alpha
                contributions = {k: round(v * keep, 4) for k, v in contributions.items()}
                contributions["ml_model"] = round(blend.alpha * ml_score, 4)
                factors = {**factors, "ml_conversion": round(p, 5), "ml_score": ml_score}
                score = round(keep * score + blend.alpha * ml_score, 4)
            pid = r["id"]
            rows.append(
                {
                    "product_id": pid,
                    "score": score,
                    "factors": factors,
                    "contributions": contributions,
                    "rule_id": rule.id,
                    "computed_at": now,
                }
            )
            old = previous.get(pid)
            if old is None or abs(old - score) >= HISTORY_MIN_DELTA:
                history.append({"product_id": pid, "score": score, "rule_id": rule.id, "computed_at": now})
            if old is None or abs(old - score) >= 0.0001:
                changed.append(pid)
        if rows:
            stmt = insert(ProductRanking).values(rows)
            ex = stmt.excluded
            await self.s.execute(
                stmt.on_conflict_do_update(
                    index_elements=["product_id"],
                    set_={
                        "score": ex.score,
                        "factors": ex.factors,
                        "contributions": ex.contributions,
                        "rule_id": ex.rule_id,
                        "computed_at": ex.computed_at,
                    },
                )
            )
        if history:
            await self.s.execute(insert(ProductRankingHistory), history)
        return changed

    async def recompute_all(
        self, *, category_path: str | None = None
    ) -> tuple[ModelVersion, list[uuid.UUID]]:
        """All active products (optionally one category subtree). Records a model_versions row."""
        run = ModelVersion(
            kind="ranking",
            version=ALGORITHM_VERSION,
            params={"category_path": category_path, "ml_model": None},
            status="running",
        )
        self.s.add(run)
        await self.s.flush()
        self._blend = await active_blend(self.s)
        if isinstance(self._blend, Blend):
            run.params = {
                **run.params,
                "ml_model": str(self._blend.model.id),
                "ml_alpha": self._blend.alpha,
            }
        changed: list[uuid.UUID] = []
        total = 0
        last: uuid.UUID | None = None
        while True:
            q = (
                select(Product.id)
                .where(Product.status == ProductStatus.ACTIVE)
                .order_by(Product.id)
                .limit(BATCH)
            )
            if category_path:
                q = q.join(Category, Category.id == Product.category_id).where(
                    (Category.path == category_path) | Category.path.startswith(category_path + "/")
                )
            if last:
                q = q.where(Product.id > last)
            ids = list(await self.s.scalars(q))
            if not ids:
                break
            changed += await self.compute(ids)
            total += len(ids)
            last = ids[-1]
        await self.s.execute(
            update(ModelVersion)
            .where(ModelVersion.id == run.id)
            .values(rows=total, status="succeeded", finished_at=func.now())
        )
        log.info("ranking_recomputed", products=total, changed=len(changed), scope=category_path or "all")
        return run, changed
