"""Rolling engagement aggregates per product (one SQL statement, run every 15 min).

popularity_score = ln(1 + weighted 30-day engagement)
    weights: view 1, click 2, wishlist 4, add-to-cart 5, purchase 10

trending_score = ln(1 + views_24h) * (views_24h + 1) / (daily baseline over the previous 6 days + 1)
    -> high when today's views are well above the product's own recent normal; a steady
       best-seller is popular but not trending.
"""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

STATS_SQL = text(
    """
    WITH agg AS (
        SELECT
            product_id,
            count(*) FILTER (WHERE event_type = 'view' AND created_at > now() - interval '24 hours') AS v24,
            count(*) FILTER (WHERE event_type = 'view' AND created_at > now() - interval '7 days')   AS v7,
            count(*) FILTER (WHERE event_type = 'view')            AS v30,
            count(*) FILTER (WHERE event_type = 'click')           AS c30,
            count(*) FILTER (WHERE event_type = 'add_to_cart')     AS cart30,
            count(*) FILTER (WHERE event_type = 'wishlist_add')    AS wish30,
            count(*) FILTER (WHERE event_type = 'purchase')        AS buy30
        FROM product_events
        WHERE created_at > now() - interval '30 days'
        GROUP BY product_id
    )
    INSERT INTO product_stats AS ps (
        product_id, views_24h, views_7d, views_30d, clicks_30d, carts_30d, wishlist_adds_30d,
        purchases_30d, popularity_score, trending_score, updated_at
    )
    SELECT
        product_id, v24, v7, v30, c30, cart30, wish30, buy30,
        ln(1 + v30 + 2 * c30 + 4 * wish30 + 5 * cart30 + 10 * buy30),
        ln(1 + v24) * (v24 + 1) / ((v7 - v24) / 6.0 + 1),
        now()
    FROM agg
    ON CONFLICT (product_id) DO UPDATE SET
        views_24h = excluded.views_24h, views_7d = excluded.views_7d, views_30d = excluded.views_30d,
        clicks_30d = excluded.clicks_30d, carts_30d = excluded.carts_30d,
        wishlist_adds_30d = excluded.wishlist_adds_30d, purchases_30d = excluded.purchases_30d,
        popularity_score = excluded.popularity_score, trending_score = excluded.trending_score,
        updated_at = excluded.updated_at
    """
)

# Products with no events in the window decay to zero. Same transaction as STATS_SQL, so now()
# is identical: rows just upserted have updated_at = now() and are not touched.
RESET_SQL = text(
    """
    UPDATE product_stats SET views_24h = 0, views_7d = 0, views_30d = 0, clicks_30d = 0, carts_30d = 0,
        wishlist_adds_30d = 0, purchases_30d = 0, popularity_score = 0, trending_score = 0, updated_at = now()
    WHERE updated_at < now() AND (views_30d > 0 OR popularity_score > 0 OR trending_score > 0)
    """
)


async def refresh_product_stats(session: AsyncSession) -> int:
    result = await session.execute(STATS_SQL)
    await session.execute(RESET_SQL)
    return int(result.rowcount or 0)  # type: ignore[attr-defined]
