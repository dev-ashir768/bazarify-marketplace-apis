"""System health snapshot + disk checks (SRS 21: monitoring, disk usage, cache limits).

Used by GET /admin/system/health and by the periodic `check_disk` task, which logs warnings or
errors and frees the disposable image cache when disk is
critical. Every probe is independent: one failing dependency never hides the others.
"""

import os
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.redis import get_redis

log = get_logger(__name__)
QUEUES = ("default", "sync", "images", "search")


@dataclass(slots=True)
class DiskUsage:
    name: str
    path: str
    total_gb: float
    used_gb: float
    free_gb: float
    used_pct: float
    status: str  # ok | warning | critical


def _status(pct: float) -> str:
    s = get_settings()
    if pct >= s.disk_critical_pct:
        return "critical"
    return "warning" if pct >= s.disk_warn_pct else "ok"


def disk_usage() -> list[DiskUsage]:
    """One entry per distinct filesystem among the paths the app writes to."""
    s = get_settings()
    paths = {
        "root": "/",
        "image_cache": s.image_cache_dir,
        "review_images": s.review_images_dir,
        "banner_images": s.banner_images_dir,
    }
    seen: set[int] = set()
    out: list[DiskUsage] = []
    for name, path in paths.items():
        try:
            if name != "root":
                os.makedirs(path, exist_ok=True)
            dev = os.stat(path).st_dev
            if dev in seen:
                continue
            seen.add(dev)
            u = shutil.disk_usage(path)
        except OSError as exc:
            log.warning("disk_probe_failed", name=name, error=str(exc))
            continue
        pct = round(100 * u.used / u.total, 1) if u.total else 0.0
        gb = 1024**3
        out.append(
            DiskUsage(
                name,
                path,
                round(u.total / gb, 2),
                round(u.used / gb, 2),
                round(u.free / gb, 2),
                pct,
                _status(pct),
            )
        )
    return out


async def _database(session: AsyncSession) -> dict[str, Any]:
    size = (await session.execute(text("SELECT pg_database_size(current_database())"))).scalar_one()
    tables = (
        await session.execute(
            text(
                """
                SELECT relname AS table, pg_total_relation_size(relid) AS bytes, n_live_tup AS rows
                FROM pg_stat_user_tables ORDER BY pg_total_relation_size(relid) DESC LIMIT 10
                """
            )
        )
    ).mappings()
    return {"size_bytes": int(size), "largest_tables": [dict(t) for t in tables]}


async def _redis() -> dict[str, Any]:
    r = get_redis()
    info = await r.info("memory")
    return {
        "used_memory": info.get("used_memory_human"),
        "queue_lengths": {q: int(await r.llen(q)) for q in QUEUES},
    }


async def _search() -> dict[str, Any]:
    from app.modules.search.client import get_client

    c = get_client()
    health = await c.cluster.health()
    alloc = await c.cat.allocation(format="json")
    disk_pct = max((float(a.get("disk.percent") or 0) for a in alloc), default=0.0)
    # OpenSearch makes indices read-only at its flood-stage watermark (95% by default).
    return {
        "cluster_status": health.get("status"),
        "disk_used_pct": disk_pct,
        "disk_status": _status(disk_pct),
    }


async def _jobs(session: AsyncSession) -> dict[str, Any]:
    rows = (
        await session.execute(
            text(
                """
                SELECT DISTINCT ON (kind) kind, status, rows, finished_at
                FROM model_versions ORDER BY kind, started_at DESC
                """
            )
        )
    ).mappings()
    last_sync = (
        await session.execute(
            text("SELECT max(finished_at) FROM provider_sync_jobs WHERE status = 'succeeded'")
        )
    ).scalar_one()
    return {"last_runs": {r["kind"]: dict(r) for r in rows}, "last_successful_sync": last_sync}


async def snapshot(session: AsyncSession) -> dict[str, Any]:
    result: dict[str, Any] = {
        "version": get_settings().app_version,
        "disk": [asdict(d) for d in disk_usage()],
    }
    probes: list[tuple[str, Callable[[], Awaitable[dict[str, Any]]]]] = [
        ("database", lambda: _database(session)),
        ("redis", _redis),
        ("search", _search),
        ("jobs", lambda: _jobs(session)),
    ]
    for name, probe in probes:
        try:
            result[name] = await probe()
        except Exception as exc:  # report, don't fail the whole snapshot
            result[name] = {"error": type(exc).__name__}
    statuses = [d["status"] for d in result["disk"]] + [result.get("search", {}).get("disk_status", "ok")]
    result["status"] = "critical" if "critical" in statuses else "warning" if "warning" in statuses else "ok"
    return result


def check_disk() -> list[DiskUsage]:
    """Log warnings/errors for full disks. Returns the critical ones."""
    critical = []
    for d in disk_usage():
        if d.status == "critical":
            log.error("disk_critical", **asdict(d))
            critical.append(d)
        elif d.status == "warning":
            log.warning("disk_warning", **asdict(d))
    return critical
