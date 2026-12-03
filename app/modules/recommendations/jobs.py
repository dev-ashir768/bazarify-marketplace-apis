"""Periodic "also viewed" computation.

Two products are related when the same visitor (user or anonymous session) interacted with both
on the same day. Score = cosine similarity of their visitor sets, so universally popular products
don't dominate every list. Sessions touching > 50 products a day are ignored (likely bots/crawlers).
"""

from sqlalchemy import func, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.ranking.models import ModelVersion

ALGORITHM_VERSION = "covisit-cosine-v1"
TOP_N = 20
MIN_SUPPORT = 2
LOOKBACK_DAYS = 60

RELATED_SQL = text(
    """
    WITH v AS (
        SELECT DISTINCT coalesce(user_id::text, session_id) AS who, product_id,
               date_trunc('day', created_at) AS day
        FROM product_events
        WHERE created_at > now() - make_interval(days => :lookback_days)
          AND event_type IN ('view', 'click', 'add_to_cart', 'wishlist_add', 'purchase')
          AND coalesce(user_id::text, session_id) IS NOT NULL
    ),
    visits AS (
        SELECT who, day, product_id FROM v
        WHERE (who, day) IN (SELECT who, day FROM v GROUP BY who, day HAVING count(*) BETWEEN 2 AND 50)
    ),
    reach AS (SELECT product_id, count(DISTINCT (who, day)) AS n FROM visits GROUP BY product_id),
    pairs AS (
        SELECT a.product_id AS p, b.product_id AS q, count(*) AS c
        FROM visits a JOIN visits b ON a.who = b.who AND a.day = b.day AND a.product_id <> b.product_id
        GROUP BY 1, 2 HAVING count(*) >= :min_support
    ),
    scored AS (
        SELECT p, q, c / sqrt(rp.n::float * rq.n) AS score,
               row_number() OVER (PARTITION BY p ORDER BY c / sqrt(rp.n::float * rq.n) DESC, q) AS rn
        FROM pairs JOIN reach rp ON rp.product_id = p JOIN reach rq ON rq.product_id = q
    )
    INSERT INTO recommendation_results (product_id, kind, related_product_id, score, computed_at)
    SELECT p, 'related', q, score, now() FROM scored WHERE rn <= :top_n
    """
)


async def compute_related(session: AsyncSession) -> int:
    run = ModelVersion(
        kind="recommendations:related",
        version=ALGORITHM_VERSION,
        params={"top_n": TOP_N, "min_support": MIN_SUPPORT, "lookback_days": LOOKBACK_DAYS},
    )
    session.add(run)
    await session.flush()
    # Atomic replace within this transaction: readers see old results until commit.
    await session.execute(text("DELETE FROM recommendation_results WHERE kind = 'related'"))
    result = await session.execute(
        RELATED_SQL, {"lookback_days": LOOKBACK_DAYS, "min_support": MIN_SUPPORT, "top_n": TOP_N}
    )
    rows = int(result.rowcount or 0)  # type: ignore[attr-defined]
    await session.execute(
        update(ModelVersion)
        .where(ModelVersion.id == run.id)
        .values(rows=rows, status="succeeded", finished_at=func.now())
    )
    return rows
