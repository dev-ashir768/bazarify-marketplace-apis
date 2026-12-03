"""Hourly rollup of product_events into product_daily_stats (today + the last 2 days, so late
events and the day boundary are always covered). Idempotent: rows are recomputed, not added to."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

ROLLUP_SQL = text(
    """
    INSERT INTO product_daily_stats AS d (
        day, product_id, views, clicks, carts, wishlists, purchases,
        search_clicks, recommendation_clicks, sessions
    )
    SELECT
        (created_at AT TIME ZONE 'UTC')::date AS day,
        product_id,
        count(*) FILTER (WHERE event_type = 'view'),
        count(*) FILTER (WHERE event_type = 'click'),
        count(*) FILTER (WHERE event_type = 'add_to_cart'),
        count(*) FILTER (WHERE event_type = 'wishlist_add'),
        count(*) FILTER (WHERE event_type = 'purchase'),
        count(*) FILTER (WHERE event_type = 'click' AND source = 'search'),
        count(*) FILTER (WHERE event_type = 'click' AND source = 'recommendation'),
        count(DISTINCT coalesce(user_id::text, session_id))
    FROM product_events
    WHERE created_at >= (((now() AT TIME ZONE 'UTC')::date - CAST(:days AS integer)) AT TIME ZONE 'UTC')
    GROUP BY 1, 2
    ON CONFLICT (day, product_id) DO UPDATE SET
        views = excluded.views, clicks = excluded.clicks, carts = excluded.carts,
        wishlists = excluded.wishlists, purchases = excluded.purchases,
        search_clicks = excluded.search_clicks, recommendation_clicks = excluded.recommendation_clicks,
        sessions = excluded.sessions
    """
)


async def rollup_daily(session: AsyncSession, days: int = 2) -> int:
    """`days` back from today (UTC). Use a larger value to backfill."""
    result = await session.execute(ROLLUP_SQL, {"days": days})
    return int(result.rowcount or 0)  # type: ignore[attr-defined]
