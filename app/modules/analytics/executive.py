# ruff: noqa: S608 - f-strings only splice the module constants below; every value is a bound param.
"""Executive dashboard: one call with headline KPIs (vs the previous period) and the panels behind them.

Periods are whole days in Pakistan time: the last `days` days including today, compared with the
`days` days just before. Revenue (GMV) is the grand total of orders that were not cancelled.
"""

from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

TZ = "Asia/Karachi"

# Window bounds as SQL fragments (timestamptz), shared by every query.
_START = f"((now() AT TIME ZONE '{TZ}')::date - (CAST(:days AS integer) - 1)) AT TIME ZONE '{TZ}'"
_PREV_START = f"((now() AT TIME ZONE '{TZ}')::date - (2 * CAST(:days AS integer) - 1)) AT TIME ZONE '{TZ}'"


class ExecutiveDashboard:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def _q(self, sql: str, **params: Any) -> list[dict[str, Any]]:
        return [dict(r) for r in (await self.s.execute(text(sql), params)).mappings()]

    async def build(self, days: int) -> dict[str, Any]:
        return {
            "days": days,
            "kpis": await self._kpis(days),
            "daily": await self._daily(days),
            "funnel": await self._funnel(days),
            "status_mix": await self._status_mix(days),
            "categories": await self._categories(days),
            "top_products": await self._top_products(days),
            "vendors": await self._vendors(days),
            "cities": await self._cities(days),
            "activity": await self._activity(days),
            "searches": await self._searches(days),
            "catalog": await self._catalog(),
        }

    async def _kpis(self, days: int) -> dict[str, Any]:
        (row,) = await self._q(
            f"""
            WITH o AS (
              SELECT created_at >= {_START} AS cur, status, grand_total,
                     coalesce(user_id::text, customer_phone) AS buyer
              FROM orders WHERE created_at >= {_PREV_START}
            ), v AS (
              SELECT created_at >= {_START} AS cur, coalesce(user_id::text, session_id) AS who
              FROM product_events WHERE created_at >= {_PREV_START}
            )
            SELECT
              (SELECT coalesce(sum(grand_total) FILTER (WHERE cur AND status <> 'cancelled'), 0) FROM o)
                AS gmv,
              (SELECT coalesce(sum(grand_total) FILTER (WHERE NOT cur AND status <> 'cancelled'), 0) FROM o)
                AS gmv_prev,
              (SELECT count(*) FILTER (WHERE cur) FROM o) AS orders,
              (SELECT count(*) FILTER (WHERE NOT cur) FROM o) AS orders_prev,
              (SELECT count(*) FILTER (WHERE cur AND status = 'cancelled') FROM o) AS cancelled,
              (SELECT count(*) FILTER (WHERE NOT cur AND status = 'cancelled') FROM o) AS cancelled_prev,
              (SELECT count(*) FILTER (WHERE cur AND status = 'delivered') FROM o) AS delivered,
              (SELECT count(*) FILTER (WHERE NOT cur AND status = 'delivered') FROM o) AS delivered_prev,
              (SELECT count(DISTINCT buyer) FILTER (WHERE cur) FROM o) AS customers,
              (SELECT count(DISTINCT buyer) FILTER (WHERE NOT cur) FROM o) AS customers_prev,
              (SELECT count(DISTINCT who) FILTER (WHERE cur) FROM v) AS visitors,
              (SELECT count(DISTINCT who) FILTER (WHERE NOT cur) FROM v) AS visitors_prev,
              (SELECT count(*) FROM users u WHERE u.created_at >= {_START}
                 AND NOT EXISTS (SELECT 1 FROM user_roles ur JOIN roles rl ON rl.id = ur.role_id
                                 WHERE ur.user_id = u.id AND rl.name <> 'customer')) AS signups,
              (SELECT count(*) FROM users u
               WHERE u.created_at >= {_PREV_START} AND u.created_at < {_START}
                 AND NOT EXISTS (SELECT 1 FROM user_roles ur JOIN roles rl ON rl.id = ur.role_id
                                 WHERE ur.user_id = u.id AND rl.name <> 'customer')) AS signups_prev
            """,
            days=days,
        )

        def pair(cur: float, prev: float) -> dict[str, float]:
            return {"value": float(cur), "previous": float(prev)}

        def ratio(a: float, b: float) -> float:
            return round(float(a) / float(b), 4) if b else 0.0

        r = row

        def live(c: str, x: str) -> float:  # orders that were not cancelled
            return float(r[c]) - float(r[x])

        return {
            "gmv": pair(r["gmv"], r["gmv_prev"]),
            "orders": pair(r["orders"], r["orders_prev"]),
            "aov": pair(
                ratio(r["gmv"], live("orders", "cancelled")),
                ratio(r["gmv_prev"], live("orders_prev", "cancelled_prev")),
            ),
            "customers": pair(r["customers"], r["customers_prev"]),
            "visitors": pair(r["visitors"], r["visitors_prev"]),
            "conversion": pair(
                ratio(r["orders"], r["visitors"]), ratio(r["orders_prev"], r["visitors_prev"])
            ),
            "cancel_rate": pair(
                ratio(r["cancelled"], r["orders"]), ratio(r["cancelled_prev"], r["orders_prev"])
            ),
            "delivered": pair(r["delivered"], r["delivered_prev"]),
            "signups": pair(r["signups"], r["signups_prev"]),
        }

    async def _daily(self, days: int) -> list[dict[str, Any]]:
        """One row per day; `*_prev` is the same weekday-offset day of the previous period."""
        return await self._q(
            f"""
            WITH g AS (
              SELECT d::date AS day FROM generate_series(
                (now() AT TIME ZONE '{TZ}')::date - (2 * CAST(:days AS integer) - 1),
                (now() AT TIME ZONE '{TZ}')::date, interval '1 day') d
            ), o AS (
              SELECT (created_at AT TIME ZONE '{TZ}')::date AS day, count(*) AS orders,
                     coalesce(sum(grand_total) FILTER (WHERE status <> 'cancelled'), 0) AS gmv
              FROM orders WHERE created_at >= {_PREV_START} GROUP BY 1
            ), v AS (
              SELECT (created_at AT TIME ZONE '{TZ}')::date AS day,
                     count(DISTINCT coalesce(user_id::text, session_id)) AS visitors,
                     count(*) FILTER (WHERE event_type = 'view') AS views
              FROM product_events WHERE created_at >= {_PREV_START} GROUP BY 1
            ), s AS (
              SELECT g.day, coalesce(o.orders, 0) AS orders, coalesce(o.gmv, 0) AS gmv,
                     coalesce(v.visitors, 0) AS visitors, coalesce(v.views, 0) AS views
              FROM g LEFT JOIN o USING (day) LEFT JOIN v USING (day)
            )
            SELECT cur.day, cur.orders, cur.gmv, cur.visitors, cur.views,
                   prev.orders AS orders_prev, prev.gmv AS gmv_prev, prev.visitors AS visitors_prev
            FROM s cur JOIN s prev ON prev.day = cur.day - CAST(:days AS integer)
            ORDER BY cur.day
            """,
            days=days,
        )

    async def _funnel(self, days: int) -> list[dict[str, Any]]:
        (row,) = await self._q(
            f"""
            WITH e AS (
              SELECT coalesce(user_id::text, session_id) AS who, event_type
              FROM product_events WHERE created_at >= {_START}
            )
            SELECT count(DISTINCT who) AS visitors,
                   count(DISTINCT who) FILTER (WHERE event_type = 'view') AS viewed,
                   count(DISTINCT who) FILTER (WHERE event_type = 'add_to_cart') AS carted,
                   (SELECT count(*) FROM orders WHERE created_at >= {_START}) AS ordered,
                   (SELECT count(*) FROM orders WHERE created_at >= {_START} AND status = 'delivered')
                     AS delivered
            FROM e
            """,
            days=days,
        )
        labels = [
            ("visitors", "Visited"),
            ("viewed", "Viewed a product"),
            ("carted", "Added to cart"),
            ("ordered", "Placed an order"),
            ("delivered", "Delivered"),
        ]
        return [{"key": k, "label": label, "value": int(row[k])} for k, label in labels]

    async def _status_mix(self, days: int) -> list[dict[str, Any]]:
        return await self._q(
            f"""
            SELECT status::text AS status, count(*) AS orders, coalesce(sum(grand_total), 0) AS value
            FROM orders WHERE created_at >= {_START} GROUP BY 1 ORDER BY 2 DESC
            """,
            days=days,
        )

    async def _categories(self, days: int) -> list[dict[str, Any]]:
        """Revenue and interest per top-level category (sold items, plus product views)."""
        return await self._q(
            f"""
            WITH top AS (
              SELECT c.id, split_part(c.path, '/', 1) AS root FROM categories c
            ), roots AS (
              SELECT path AS root, name FROM categories WHERE path NOT LIKE '%/%'
            ), sold AS (
              SELECT t.root, sum(i.line_total) AS revenue, sum(i.quantity) AS units
              FROM order_items i
              JOIN vendor_orders vo ON vo.id = i.vendor_order_id
              JOIN orders o ON o.id = vo.order_id
              JOIN products p ON p.id = i.product_id JOIN top t ON t.id = p.category_id
              WHERE o.created_at >= {_START} AND o.status <> 'cancelled'
              GROUP BY 1
            ), seen AS (
              SELECT t.root, count(*) AS views
              FROM product_events e JOIN products p ON p.id = e.product_id JOIN top t ON t.id = p.category_id
              WHERE e.created_at >= {_START} AND e.event_type = 'view'
              GROUP BY 1
            )
            SELECT r.name AS category, coalesce(sold.revenue, 0) AS revenue, coalesce(sold.units, 0) AS units,
                   coalesce(seen.views, 0) AS views
            FROM roots r LEFT JOIN sold ON sold.root = r.root LEFT JOIN seen ON seen.root = r.root
            WHERE coalesce(sold.revenue, 0) > 0 OR coalesce(seen.views, 0) > 0
            ORDER BY revenue DESC, views DESC LIMIT 8
            """,
            days=days,
        )

    async def _top_products(self, days: int) -> list[dict[str, Any]]:
        return await self._q(
            f"""
            WITH sold AS (
              SELECT i.product_id, sum(i.line_total) AS revenue, sum(i.quantity) AS units,
                     max(i.image_url) AS image_url, max(i.title) AS title
              FROM order_items i
              JOIN vendor_orders vo ON vo.id = i.vendor_order_id JOIN orders o ON o.id = vo.order_id
              WHERE o.created_at >= {_START} AND o.status <> 'cancelled' AND i.product_id IS NOT NULL
              GROUP BY 1
            ), seen AS (
              SELECT product_id, count(*) FILTER (WHERE event_type = 'view') AS views,
                     count(*) FILTER (WHERE event_type = 'add_to_cart') AS carts
              FROM product_events WHERE created_at >= {_START} GROUP BY 1
            )
            SELECT p.id, p.slug, coalesce(sold.title, p.title) AS title, sold.image_url,
                   coalesce(sold.revenue, 0) AS revenue, coalesce(sold.units, 0) AS units,
                   coalesce(seen.views, 0) AS views, coalesce(seen.carts, 0) AS carts
            FROM products p
            LEFT JOIN sold ON sold.product_id = p.id LEFT JOIN seen ON seen.product_id = p.id
            WHERE sold.product_id IS NOT NULL OR coalesce(seen.views, 0) > 0
            ORDER BY revenue DESC, carts DESC, views DESC LIMIT 8
            """,
            days=days,
        )

    async def _vendors(self, days: int) -> list[dict[str, Any]]:
        return await self._q(
            f"""
            SELECT p.id AS provider_id, p.name,
                   count(vo.id) AS orders,
                   coalesce(sum(vo.items_total)
                     FILTER (WHERE vo.state::text NOT IN ('cancelled', 'returned', 'failed')), 0) AS revenue,
                   count(vo.id) FILTER (WHERE vo.state::text = 'delivered') AS delivered,
                   count(vo.id) FILTER (WHERE vo.state::text = 'cancelled') AS cancelled,
                   (SELECT count(*) FROM product_offers po WHERE po.provider_id = p.id AND po.is_active)
                     AS live_offers
            FROM providers p
            LEFT JOIN vendor_orders vo ON vo.provider_id = p.id
              AND vo.order_id IN (SELECT id FROM orders WHERE created_at >= {_START})
            WHERE p.is_active
            GROUP BY p.id ORDER BY revenue DESC, live_offers DESC LIMIT 8
            """,
            days=days,
        )

    async def _cities(self, days: int) -> list[dict[str, Any]]:
        return await self._q(
            f"""
            SELECT initcap(lower(trim(city))) AS city, count(*) AS orders,
                   coalesce(sum(grand_total) FILTER (WHERE status <> 'cancelled'), 0) AS revenue
            FROM orders WHERE created_at >= {_START}
            GROUP BY 1 ORDER BY revenue DESC, orders DESC LIMIT 8
            """,
            days=days,
        )

    async def _activity(self, days: int) -> list[dict[str, Any]]:
        """Shopper activity by weekday (0 = Monday) and hour, Pakistan time."""
        return await self._q(
            f"""
            SELECT (extract(isodow FROM created_at AT TIME ZONE '{TZ}')::int - 1) AS weekday,
                   extract(hour FROM created_at AT TIME ZONE '{TZ}')::int AS hour,
                   count(*) AS events
            FROM product_events WHERE created_at >= {_START}
            GROUP BY 1, 2
            """,
            days=days,
        )

    async def _searches(self, days: int) -> dict[str, Any]:
        top = await self._q(
            f"""
            SELECT coalesce(normalized_query, lower(query)) AS query, count(*) AS searches,
                   bool_or(results_count = 0) AND bool_and(results_count = 0) AS no_results
            FROM search_events WHERE created_at >= {_START} AND coalesce(normalized_query, query) <> ''
            GROUP BY 1 ORDER BY 2 DESC LIMIT 10
            """,
            days=days,
        )
        (row,) = await self._q(
            f"""
            SELECT count(*) AS total, count(*) FILTER (WHERE results_count = 0) AS zero_results
            FROM search_events WHERE created_at >= {_START}
            """,
            days=days,
        )
        return {"top": top, "total": int(row["total"]), "zero_results": int(row["zero_results"])}

    async def _catalog(self) -> dict[str, Any]:
        (row,) = await self._q(
            """
            SELECT
              (SELECT count(*) FROM products WHERE status = 'active') AS live_products,
              (SELECT count(*) FROM products WHERE status = 'active' AND in_stock) AS in_stock,
              (SELECT count(*) FROM products WHERE status = 'active' AND category_id IS NULL)
                AS uncategorized,
              (SELECT count(*) FROM stores WHERE status = 'active') AS live_stores,
              (SELECT count(*) FROM providers WHERE is_active) AS live_vendors,
              (SELECT count(*) FROM product_offers WHERE is_active) AS live_offers,
              (SELECT count(*) FROM product_images
                 WHERE is_active AND quality_status IN ('invalid', 'inaccessible', 'processing_failed'))
                AS broken_images,
              (SELECT round(avg(rating)::numeric, 2) FROM reviews WHERE status = 'approved') AS avg_rating,
              (SELECT count(*) FROM reviews WHERE status = 'approved') AS reviews
            """
        )
        return row
