"""Order history for the future: customer history per phone and vendor performance.

Computed from orders / vendor_orders / API logs on request (always exact, nothing to keep in
sync). Nothing here blocks or changes an order: flags are information for admins, and the
data a later fraud check or vendor score can be built on.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.orders.schemas import normalize_phone

CUSTOMER_SQL = text(
    """
    SELECT count(DISTINCT o.id) AS orders,
           min(o.created_at) AS first_order_at, max(o.created_at) AS last_order_at,
           count(vo.id) AS vendor_parts,
           count(vo.id) FILTER (WHERE vo.state = 'delivered') AS delivered,
           count(vo.id) FILTER (WHERE vo.state = 'cancelled') AS cancelled,
           count(vo.id) FILTER (WHERE vo.state = 'returned') AS returned,
           count(vo.id) FILTER (WHERE vo.state = 'failed') AS failed,
           count(vo.id) FILTER (WHERE vo.state IN ('pending_submission','submitted','confirmed','shipped'))
               AS open,
           coalesce(sum(vo.cod_amount) FILTER (WHERE vo.state = 'delivered'), 0) AS cod_collected,
           count(DISTINCT o.user_id) AS accounts,
           count(DISTINCT o.ip) AS ips
    FROM orders o JOIN vendor_orders vo ON vo.order_id = o.id
    WHERE o.customer_phone = :phone
    """
)
CUSTOMER_REASONS_SQL = text(
    """
    SELECT vo.cancel_reason AS reason, count(*) AS n
    FROM orders o JOIN vendor_orders vo ON vo.order_id = o.id
    WHERE o.customer_phone = :phone AND vo.cancel_reason IS NOT NULL
    GROUP BY 1 ORDER BY 2 DESC
    """
)

VENDOR_SQL = text(
    """
    SELECT vo.provider_id, p.name AS provider_name,
           count(*) AS vendor_orders,
           count(*) FILTER (WHERE vo.state = 'failed') AS failed,
           count(*) FILTER (WHERE vo.submitted_at IS NOT NULL) AS accepted,
           count(*) FILTER (WHERE vo.state = 'delivered') AS delivered,
           count(*) FILTER (WHERE vo.state = 'cancelled') AS cancelled,
           count(*) FILTER (WHERE vo.state = 'returned') AS returned,
           count(*) FILTER (WHERE vo.state IN ('pending_submission','submitted','confirmed','shipped'))
               AS open,
           coalesce(sum(vo.cod_amount) FILTER (WHERE vo.state = 'delivered'), 0) AS cod_collected,
           avg(vo.submit_attempts) AS avg_submit_attempts,
           avg(extract(epoch FROM vo.confirmed_at - vo.created_at) / 60) AS avg_minutes_to_confirm,
           avg(extract(epoch FROM vo.closed_at - vo.created_at) / 3600)
               FILTER (WHERE vo.state = 'delivered') AS avg_hours_to_deliver
    FROM vendor_orders vo JOIN providers p ON p.id = vo.provider_id
    WHERE vo.created_at >= :since
      AND (CAST(:provider AS uuid) IS NULL OR vo.provider_id = CAST(:provider AS uuid))
    GROUP BY vo.provider_id, p.name
    ORDER BY count(*) DESC
    """
)
VENDOR_REASONS_SQL = text(
    """
    SELECT provider_id, cancel_reason AS reason, count(*) AS n
    FROM vendor_orders
    WHERE created_at >= :since AND cancel_reason IS NOT NULL
      AND (CAST(:provider AS uuid) IS NULL OR provider_id = CAST(:provider AS uuid))
    GROUP BY 1, 2
    """
)
VENDOR_API_SQL = text(
    """
    SELECT provider_id, count(*) AS calls, count(*) FILTER (WHERE NOT success) AS errors,
           avg(duration_ms) AS avg_ms,
           percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms) AS p95_ms
    FROM vendor_order_api_logs
    WHERE created_at >= :since AND (CAST(:provider AS uuid) IS NULL OR provider_id = CAST(:provider AS uuid))
    GROUP BY 1
    """
)


def _rate(part: int, whole: int) -> float | None:
    return round(part / whole, 4) if whole else None


def _num(v: Any, digits: int = 1) -> float | None:
    return round(float(v), digits) if v is not None else None


def customer_flags(c: dict[str, Any], reasons: dict[str, int]) -> list[str]:
    """Informational only (shown to admins); nothing is blocked automatically."""
    flags = []
    closed = c["delivered"] + c["cancelled"] + c["returned"]
    if reasons.get("fake_order", 0) >= 1:
        flags.append("flagged_fake_by_vendor")
    refusals = reasons.get("customer_refused", 0)
    if refusals >= 2 and closed and refusals / closed >= 0.5:
        flags.append("often_refuses_delivery")
    if reasons.get("customer_unreachable", 0) >= 2:
        flags.append("often_unreachable")
    if c["accounts"] > 2:
        flags.append("many_accounts_same_phone")
    if closed >= 3 and c["delivered"] / closed < 0.5:
        flags.append("low_delivery_rate")
    return flags


async def customer_history(session: AsyncSession, phone: str) -> dict[str, Any]:
    try:
        phone = normalize_phone(phone)
    except ValueError:
        phone = phone.strip()
    row = (await session.execute(CUSTOMER_SQL, {"phone": phone})).mappings().one()
    c = dict(row)
    reasons = {r.reason: r.n for r in await session.execute(CUSTOMER_REASONS_SQL, {"phone": phone})}
    closed = c["delivered"] + c["cancelled"] + c["returned"]
    return {
        "phone": phone,
        "orders": c["orders"],
        "vendor_orders": c["vendor_parts"],
        "delivered": c["delivered"],
        "cancelled": c["cancelled"],
        "returned": c["returned"],
        "failed": c["failed"],
        "open": c["open"],
        "delivery_rate": _rate(c["delivered"], closed),
        "cod_collected": str(c["cod_collected"]),
        "cancel_reasons": reasons,
        "accounts": c["accounts"],
        "first_order_at": c["first_order_at"],
        "last_order_at": c["last_order_at"],
        "flags": customer_flags(c, reasons),
    }


async def vendor_performance(
    session: AsyncSession, since: datetime, provider_id: uuid.UUID | None = None
) -> list[dict[str, Any]]:
    params = {"since": since, "provider": str(provider_id) if provider_id else None}
    reasons: dict[uuid.UUID, dict[str, int]] = {}
    for rr in await session.execute(VENDOR_REASONS_SQL, params):
        reasons.setdefault(rr.provider_id, {})[rr.reason] = rr.n
    api = {ar.provider_id: ar for ar in await session.execute(VENDOR_API_SQL, params)}
    out = []
    for r in (await session.execute(VENDOR_SQL, params)).mappings():
        closed = r["delivered"] + r["cancelled"] + r["returned"]
        a = api.get(r["provider_id"])
        out.append(
            {
                "provider_id": r["provider_id"],
                "provider_name": r["provider_name"],
                "vendor_orders": r["vendor_orders"],
                "delivered": r["delivered"],
                "cancelled": r["cancelled"],
                "returned": r["returned"],
                "failed": r["failed"],
                "open": r["open"],
                "acceptance_rate": _rate(r["accepted"], r["accepted"] + r["failed"]),
                "delivery_rate": _rate(r["delivered"], closed),
                "cancel_rate": _rate(r["cancelled"], closed),
                "return_rate": _rate(r["returned"], closed),
                "cancel_reasons": reasons.get(r["provider_id"], {}),
                "cod_collected": str(r["cod_collected"]),
                "avg_submit_attempts": _num(r["avg_submit_attempts"], 2),
                "avg_minutes_to_confirm": _num(r["avg_minutes_to_confirm"]),
                "avg_hours_to_deliver": _num(r["avg_hours_to_deliver"]),
                "api_calls": a.calls if a else 0,
                "api_error_rate": _rate(a.errors, a.calls) if a else None,
                "api_avg_ms": _num(a.avg_ms, 0) if a else None,
                "api_p95_ms": _num(a.p95_ms, 0) if a else None,
            }
        )
    return out
