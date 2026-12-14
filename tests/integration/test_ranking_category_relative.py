"""Category-relative rating/review factors written at rank recompute."""
import uuid
from typing import Any

import pytest
from sqlalchemy import text

from app.modules.ranking.engine import RankingEngine
from app.modules.ranking.models import ProductRanking
from tests.integration.test_engagement import _catalog


@pytest.mark.asyncio
async def test_engine_stores_category_relative_quality(sessionmaker: Any) -> None:
    pids = await _catalog(sessionmaker, 9_300, count=2)
    a, b = uuid.UUID(pids[0]), uuid.UUID(pids[1])

    async with sessionmaker() as s:
        # Same category so percent_rank has peers to compare.
        cat = (
            await s.execute(text("SELECT category_id FROM products WHERE id = :a"), {"a": a})
        ).scalar_one()
        await s.execute(text("UPDATE products SET category_id = :c WHERE id = :b"), {"c": cat, "b": b})
        await s.execute(
            text(
                """
                INSERT INTO rating_aggregates
                  (product_id, review_count, rating_sum, rating_avg, rating_adjusted,
                   count_1, count_2, count_3, count_4, count_5, verified_count)
                VALUES
                  (:a, 40, 192, 4.8, 4.8, 0, 0, 0, 8, 32, 0),
                  (:b, 2, 4, 2.0, 2.0, 0, 2, 0, 0, 0, 0)
                ON CONFLICT (product_id) DO UPDATE SET
                  review_count = EXCLUDED.review_count,
                  rating_sum = EXCLUDED.rating_sum,
                  rating_avg = EXCLUDED.rating_avg,
                  rating_adjusted = EXCLUDED.rating_adjusted,
                  count_1 = EXCLUDED.count_1,
                  count_2 = EXCLUDED.count_2,
                  count_3 = EXCLUDED.count_3,
                  count_4 = EXCLUDED.count_4,
                  count_5 = EXCLUDED.count_5
                """
            ),
            {"a": a, "b": b},
        )
        await RankingEngine(s).compute([a, b])
        await s.commit()

    async with sessionmaker() as s:
        ra = await s.get(ProductRanking, a)
        rb = await s.get(ProductRanking, b)
    assert ra is not None and rb is not None
    assert ra.factors["rating_vs_category"] > rb.factors["rating_vs_category"]
    assert ra.factors["review_confidence_vs_category"] > rb.factors["review_confidence_vs_category"]
    assert ra.factors["rating"] > rb.factors["rating"]
