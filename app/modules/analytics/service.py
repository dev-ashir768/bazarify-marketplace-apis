"""Admin analytics (SRS 13, 22 Phase 8). Read-only SQL over rollups and operational tables.

Each method returns JSON-ready dicts for a dashboard panel. Product/engagement panels read the
daily rollup; search reads search_events (indexed by time); ops panels read their own tables.
"""

import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.images.cache import ImageCache
from app.modules.images.settings import load_image_settings
from app.modules.images.storage.local_fs import get_storage


def _rows(result: Any) -> list[dict[str, Any]]:
    return [dict(r) for r in result.mappings()]


class AnalyticsService:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def _q(self, sql: str, **params: Any) -> list[dict[str, Any]]:
        return _rows(await self.s.execute(text(sql), params))

    async def overview(self) -> dict[str, Any]:
        (row,) = await self._q(
            """
            SELECT
              (SELECT count(*) FROM products WHERE status = 'active')            AS active_products,
              (SELECT count(*) FROM products WHERE status = 'inactive')          AS inactive_products,
              (SELECT count(*) FROM product_offers WHERE is_active)              AS active_offers,
              (SELECT count(*) FROM providers WHERE is_active)                   AS active_providers,
              (SELECT count(*) FROM match_candidates WHERE status = 'pending')   AS pending_matches,
              (SELECT count(*) FROM reviews WHERE status = 'pending')            AS pending_reviews,
              (SELECT count(*) FROM review_reports WHERE status = 'open')        AS open_reports,
              (SELECT count(*) FROM provider_sync_jobs
                 WHERE status = 'failed' AND created_at > now() - interval '24 hours') AS failed_syncs_24h,
              (SELECT count(*) FROM product_images
                 WHERE is_active AND quality_status IN ('invalid', 'inaccessible', 'processing_failed'))
                                                                                  AS broken_images,
              (SELECT count(DISTINCT coalesce(user_id::text, session_id)) FROM product_events
                 WHERE created_at > now() - interval '24 hours')                  AS visitors_24h,
              (SELECT count(*) FROM search_events WHERE created_at > now() - interval '24 hours')
                                                                                  AS searches_24h,
              (SELECT count(*) FROM orders WHERE created_at > now() - interval '24 hours') AS orders_24h,
              (SELECT coalesce(sum(grand_total), 0) FROM orders
                 WHERE created_at > now() - interval '24 hours' AND status <> 'cancelled') AS order_value_24h,
              (SELECT count(*) FROM orders WHERE status = 'action_required')     AS orders_needing_action
            """
        )
        return row

    async def sync(self, days: int) -> list[dict[str, Any]]:
        return await self._q(
            """
            SELECT p.id AS provider_id, p.name, p.is_active,
                   p.last_full_sync_at, p.last_incremental_sync_at,
                   count(j.id) AS jobs,
                   count(j.id) FILTER (WHERE j.status = 'succeeded') AS succeeded,
                   count(j.id) FILTER (WHERE j.status = 'failed') AS failed,
                   round(100.0 * count(j.id) FILTER (WHERE j.status = 'succeeded')
                         / nullif(count(j.id) FILTER (WHERE j.status IN ('succeeded', 'failed')), 0), 1)
                     AS success_rate_pct,
                   round(avg(extract(epoch FROM j.finished_at - j.started_at))
                         FILTER (WHERE j.status = 'succeeded')::numeric, 1) AS avg_duration_s,
                   coalesce(sum(j.items_seen), 0) AS items_seen,
                   coalesce(sum(j.items_created), 0) AS items_created,
                   coalesce(sum(j.items_updated), 0) AS items_updated,
                   (SELECT error_message FROM provider_sync_jobs f
                     WHERE f.provider_id = p.id AND f.status = 'failed'
                     ORDER BY f.created_at DESC LIMIT 1) AS last_error
            FROM providers p
            LEFT JOIN provider_sync_jobs j
              ON j.provider_id = p.id AND j.created_at > now() - make_interval(days => CAST(:days AS integer))
            GROUP BY p.id ORDER BY p.name
            """,
            days=days,
        )

    async def products(self, days: int, limit: int) -> dict[str, Any]:
        base = """
            SELECT p.id, p.title, p.slug, sum(d.{col}) AS value
            FROM product_daily_stats d JOIN products p ON p.id = d.product_id
            WHERE d.day > current_date - CAST(:days AS integer)
            GROUP BY p.id HAVING sum(d.{col}) > 0 ORDER BY value DESC, p.id LIMIT :limit
        """
        return {
            "most_viewed": await self._q(base.format(col="views"), days=days, limit=limit),
            "most_added_to_cart": await self._q(base.format(col="carts"), days=days, limit=limit),
            "most_wishlisted": await self._q(base.format(col="wishlists"), days=days, limit=limit),
            "best_view_to_cart": await self._q(
                """
                SELECT p.id, p.title, sum(d.views) AS views, sum(d.carts) AS carts,
                       round(100.0 * sum(d.carts) / sum(d.views), 2) AS conversion_pct
                FROM product_daily_stats d JOIN products p ON p.id = d.product_id
                WHERE d.day > current_date - CAST(:days AS integer)
                GROUP BY p.id HAVING sum(d.views) >= 20
                ORDER BY conversion_pct DESC, views DESC LIMIT :limit
                """,
                days=days,
                limit=limit,
            ),
            "popular_categories": await self._q(
                """
                SELECT split_part(c.path, '/', 1) AS category, sum(d.views) AS views, sum(d.carts) AS carts
                FROM product_daily_stats d
                JOIN products p ON p.id = d.product_id JOIN categories c ON c.id = p.category_id
                WHERE d.day > current_date - CAST(:days AS integer)
                GROUP BY 1 ORDER BY views DESC LIMIT :limit
                """,
                days=days,
                limit=limit,
            ),
        }

    async def product(self, product_id: uuid.UUID, days: int) -> dict[str, Any]:
        series = await self._q(
            """
            SELECT g.day::date AS day, coalesce(d.views, 0) AS views, coalesce(d.clicks, 0) AS clicks,
                   coalesce(d.carts, 0) AS carts, coalesce(d.wishlists, 0) AS wishlists,
                   coalesce(d.purchases, 0) AS purchases
            FROM generate_series(
                current_date - (CAST(:days AS integer) - 1), current_date, interval '1 day'
            ) g(day)
            LEFT JOIN product_daily_stats d ON d.day = g.day::date AND d.product_id = :pid
            ORDER BY 1
            """,
            days=days,
            pid=product_id,
        )
        (info,) = await self._q(
            """
            SELECT p.title, p.status, p.min_price, p.offer_count,
                   r.score AS rank_score, ra.rating_avg, ra.review_count,
                   ps.popularity_score, ps.trending_score
            FROM products p
            LEFT JOIN product_rankings r ON r.product_id = p.id
            LEFT JOIN rating_aggregates ra ON ra.product_id = p.id
            LEFT JOIN product_stats ps ON ps.product_id = p.id
            WHERE p.id = :pid
            """,
            pid=product_id,
        ) or [{}]
        totals = {
            k: sum(int(r[k]) for r in series) for k in ("views", "clicks", "carts", "wishlists", "purchases")
        }
        return {"product": info, "totals": totals, "daily": series}

    async def search(self, days: int, limit: int) -> dict[str, Any]:
        window = "created_at > now() - make_interval(days => CAST(:days AS integer))"
        (conv,) = await self._q(
            f"""
            WITH s AS (SELECT id FROM search_events WHERE {window}),
                 clicked AS (
                   SELECT DISTINCT (context->>'search_id')::uuid AS sid FROM product_events
                   WHERE event_type = 'click' AND source = 'search' AND {window}
                     AND context ? 'search_id' AND context->>'search_id' ~ '^[0-9a-f-]{{36}}$'
                 )
            SELECT (SELECT count(*) FROM s) AS searches,
                   (SELECT count(*) FROM s JOIN clicked c ON c.sid = s.id) AS searches_with_click
            """,  # noqa: S608 - only the fixed `window` fragment is interpolated
            days=days,
        )
        searches = int(conv["searches"])
        return {
            "searches": searches,
            "click_through_pct": round(100 * int(conv["searches_with_click"]) / searches, 2)
            if searches
            else 0.0,
            "daily": await self._q(
                f"SELECT created_at::date AS day, count(*) AS searches FROM search_events "  # noqa: S608
                f"WHERE {window} GROUP BY 1 ORDER BY 1",
                days=days,
            ),
            "top_queries": await self._q(
                f"""
                SELECT normalized_query AS query, count(*) AS searches,
                       round(avg(results_count), 1) AS avg_results
                FROM search_events WHERE {window} AND normalized_query IS NOT NULL
                GROUP BY 1 ORDER BY searches DESC LIMIT :limit
                """,  # noqa: S608
                days=days,
                limit=limit,
            ),
            "zero_result_queries": await self._q(
                f"""
                SELECT normalized_query AS query, count(*) AS searches
                FROM search_events WHERE {window} AND normalized_query IS NOT NULL AND results_count = 0
                GROUP BY 1 ORDER BY searches DESC LIMIT :limit
                """,  # noqa: S608
                days=days,
                limit=limit,
            ),
        }

    async def recommendations(self, days: int) -> list[dict[str, Any]]:
        """Clicks per recommendation kind, and how many of those led to add-to-cart (same visitor+product)."""
        return await self._q(
            """
            WITH rc AS (
              SELECT coalesce(context->>'rec_kind', 'unknown') AS kind,
                     coalesce(user_id::text, session_id) AS who, product_id, min(created_at) AS at
              FROM product_events
              WHERE event_type = 'click' AND source = 'recommendation'
                AND created_at > now() - make_interval(days => CAST(:days AS integer))
              GROUP BY 1, 2, 3
            )
            SELECT rc.kind, count(*) AS clicks,
                   count(*) FILTER (WHERE EXISTS (
                     SELECT 1 FROM product_events e
                     WHERE e.event_type = 'add_to_cart' AND e.product_id = rc.product_id
                       AND coalesce(e.user_id::text, e.session_id) = rc.who AND e.created_at >= rc.at
                   )) AS carts_after_click
            FROM rc GROUP BY rc.kind ORDER BY clicks DESC
            """,
            days=days,
        )

    async def ranking(self, limit: int) -> dict[str, Any]:
        return {
            "score_distribution": await self._q(
                """
                SELECT least(width_bucket(score, 0, 1, 10), 10) AS bucket,
                       round((least(width_bucket(score, 0, 1, 10), 10) - 1) / 10.0, 1) AS from_score,
                       count(*) AS products
                FROM product_rankings GROUP BY 1 ORDER BY 1
                """
            ),
            "average_factors": (
                await self._q(
                    """
                    SELECT key AS factor, round(avg(value::float)::numeric, 4) AS avg
                    FROM product_rankings, jsonb_each_text(factors) GROUP BY key ORDER BY key
                    """
                )
            ),
            "products_per_rule": await self._q(
                """
                SELECT coalesce(rr.name, 'built-in default') AS rule, count(*) AS products,
                       round(avg(r.score)::numeric, 4) AS avg_score
                FROM product_rankings r LEFT JOIN ranking_rules rr ON rr.id = r.rule_id
                GROUP BY 1 ORDER BY products DESC
                """
            ),
            "biggest_movers_7d": await self._q(
                """
                WITH h AS (
                  SELECT product_id,
                         (array_agg(score ORDER BY computed_at))[1] AS first_score,
                         (array_agg(score ORDER BY computed_at DESC))[1] AS last_score
                  FROM product_ranking_history WHERE computed_at > now() - interval '7 days'
                  GROUP BY product_id
                )
                SELECT p.id, p.title, round(h.first_score::numeric, 4) AS from_score,
                       round(h.last_score::numeric, 4) AS to_score,
                       round((h.last_score - h.first_score)::numeric, 4) AS change
                FROM h JOIN products p ON p.id = h.product_id
                WHERE h.first_score <> h.last_score
                ORDER BY abs(h.last_score - h.first_score) DESC LIMIT :limit
                """,
                limit=limit,
            ),
        }

    async def images(self) -> dict[str, Any]:
        return {
            "by_quality": await self._q(
                "SELECT quality_status, count(*) AS images FROM product_images "
                "WHERE is_active GROUP BY 1 ORDER BY 2 DESC"
            ),
            "by_processing": await self._q(
                "SELECT processing_status, count(*) AS images FROM product_images WHERE is_active GROUP BY 1"
            ),
            "recent_failures": await self._q(
                """
                SELECT id, product_id, provider_image_url, quality_status, error_message, updated_at
                FROM product_images
                WHERE is_active AND quality_status IN ('invalid', 'inaccessible', 'processing_failed')
                ORDER BY updated_at DESC LIMIT 20
                """
            ),
            "cache": await ImageCache(self.s, get_storage(), await load_image_settings(self.s)).stats(),
        }

    async def orders(self, days: int) -> dict[str, Any]:
        """Daily orders + value (PKR, timezone Asia/Karachi) and the status mix for the period."""
        series = await self._q(
            """
            SELECT g.day::date AS day,
                   count(o.id) AS orders,
                   coalesce(sum(o.grand_total) FILTER (WHERE o.status <> 'cancelled'), 0) AS order_value,
                   count(o.id) FILTER (WHERE o.status = 'delivered') AS delivered,
                   count(o.id) FILTER (WHERE o.status = 'cancelled') AS cancelled
            FROM generate_series(
                (now() AT TIME ZONE 'Asia/Karachi')::date - (CAST(:days AS integer) - 1),
                (now() AT TIME ZONE 'Asia/Karachi')::date, interval '1 day'
            ) g(day)
            LEFT JOIN orders o ON (o.created_at AT TIME ZONE 'Asia/Karachi')::date = g.day::date
            GROUP BY g.day ORDER BY g.day
            """,
            days=days,
        )
        statuses = await self._q(
            """
            SELECT status, count(*) AS orders, coalesce(sum(grand_total), 0) AS value
            FROM orders
            WHERE created_at >= (now() AT TIME ZONE 'Asia/Karachi')::date - (CAST(:days AS integer) - 1)
            GROUP BY status ORDER BY count(*) DESC
            """,
            days=days,
        )
        total_orders = sum(int(d["orders"]) for d in series)
        total_value = sum(float(d["order_value"]) for d in series)
        return {
            "days": days,
            "orders": total_orders,
            "order_value": round(total_value, 2),
            "average_order_value": round(total_value / total_orders, 2) if total_orders else 0,
            "series": series,
            "by_status": statuses,
        }

    async def engagement(self, days: int) -> list[dict[str, Any]]:
        return await self._q(
            """
            SELECT g.day::date AS day,
                   coalesce(sum(d.views), 0) AS views, coalesce(sum(d.clicks), 0) AS clicks,
                   coalesce(sum(d.carts), 0) AS carts, coalesce(sum(d.wishlists), 0) AS wishlists,
                   coalesce(sum(d.purchases), 0) AS purchases,
                   (SELECT count(DISTINCT coalesce(user_id::text, session_id)) FROM product_events e
                     WHERE e.created_at >= g.day AND e.created_at < g.day + interval '1 day') AS visitors
            FROM generate_series(
                current_date - (CAST(:days AS integer) - 1), current_date, interval '1 day'
            ) g(day)
            LEFT JOIN product_daily_stats d ON d.day = g.day::date
            GROUP BY g.day ORDER BY g.day
            """,
            days=days,
        )
