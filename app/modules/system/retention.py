"""Data retention: delete old rows from high-volume tables (off until days are configured).

Each policy maps a setting (days, 0 = keep forever) to a table and its timestamp column. Deletes
run in small batches so they never hold long locks on busy tables. Minimums protect features that
read history: popularity/trending/related recommendations look back up to 60 days of events.

Daily rollups (product_daily_stats) and aggregates are kept, so dashboards still show history
after raw events are gone. Orders, reviews and their status history are never deleted here.
"""

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.logging import get_logger

log = get_logger(__name__)
BATCH = 5000
MAX_BATCHES_PER_RUN = 200  # <= 1M rows per table per run; the rest goes next run


@dataclass(frozen=True, slots=True)
class Policy:
    setting: str
    table: str
    column: str
    minimum_days: int
    why: str


POLICIES = (
    Policy("retention_product_events_days", "product_events", "created_at", 60,
           "popularity/trending use 30 days, related recommendations 60 days"),
    Policy("retention_search_events_days", "search_events", "created_at", 7, "search analytics windows"),
    Policy("retention_audit_logs_days", "audit_logs", "created_at", 90, "audit trail"),
    Policy("retention_sync_logs_days", "provider_sync_logs", "created_at", 7, "sync troubleshooting"),
    Policy("retention_price_history_days", "price_history", "recorded_at", 30, "price history charts"),
    Policy("retention_ranking_history_days", "product_ranking_history", "computed_at", 7,
           "ranking movers (7 days)"),
    Policy("retention_vendor_api_logs_days", "vendor_order_api_logs", "created_at", 90,
           "vendor disputes / COD reconciliation"),
)  # fmt: skip


def validate_settings() -> list[str]:
    """Human-readable problems with the configured values (empty = OK)."""
    s = get_settings()
    problems = []
    for p in POLICIES:
        days = getattr(s, p.setting)
        if 0 < days < p.minimum_days:
            problems.append(f"{p.setting.upper()}={days} is below the minimum {p.minimum_days} ({p.why})")
    return problems


async def apply_retention(session: AsyncSession) -> dict[str, int]:
    """Delete expired rows for every configured policy. Returns rows deleted per table."""
    s = get_settings()
    problems = validate_settings()
    deleted: dict[str, int] = {}
    for p in POLICIES:
        days = getattr(s, p.setting)
        if days <= 0:
            continue  # keep forever
        if days < p.minimum_days:
            log.error("retention_skipped_unsafe", table=p.table, days=days, minimum=p.minimum_days)
            continue
        total = 0
        # Table/column names come from the POLICIES constant above, never from input.
        older = f"{p.column} < now() - make_interval(days => :days)"
        stmt = text(
            f"DELETE FROM {p.table} WHERE ctid IN (SELECT ctid FROM {p.table} WHERE {older} LIMIT :batch)"  # noqa: S608
        )
        for _ in range(MAX_BATCHES_PER_RUN):
            n = int((await session.execute(stmt, {"days": days, "batch": BATCH})).rowcount or 0)  # type: ignore[attr-defined]
            await session.commit()  # short transactions: no long locks
            total += n
            if n < BATCH:
                break
        deleted[p.table] = total
    if problems:
        log.error("retention_config_problems", problems=problems)
    log.info("retention_applied", **deleted)
    return deleted


async def status(session: AsyncSession) -> list[dict[str, object]]:
    s = get_settings()
    out = []
    for p in POLICIES:
        oldest, rows = (
            await session.execute(text(f"SELECT min({p.column}), count(*) FROM {p.table}"))  # noqa: S608
        ).one()
        days = getattr(s, p.setting)
        out.append(
            {
                "table": p.table,
                "setting": p.setting.upper(),
                "days": days,
                "policy": "keep forever" if days == 0 else f"delete after {days} days",
                "minimum_days": p.minimum_days,
                "rows": rows,
                "oldest": oldest,
            }
        )
    return out
