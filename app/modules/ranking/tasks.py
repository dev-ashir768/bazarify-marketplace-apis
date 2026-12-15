"""Periodic maintenance jobs: engagement stats, ranking, recommendations, rollups, token pruning
(queue: default)."""

import asyncio
from dataclasses import asdict
from typing import Any

from app.core.db import worker_sessionmaker
from app.core.logging import get_logger
from app.core.website_cache import CATALOG, notify_website_revalidate
from app.modules.analytics.rollup import rollup_daily
from app.modules.images.cache import ImageCache
from app.modules.images.settings import load_image_settings
from app.modules.images.storage.local_fs import get_storage
from app.modules.ranking import ml
from app.modules.ranking.engine import RankingEngine
from app.modules.recommendations.jobs import compute_related
from app.modules.system.health import check_disk
from app.modules.system.retention import apply_retention
from app.modules.tracking.stats import refresh_product_stats
from app.modules.users.service import prune_refresh_tokens
from app.workers.celery_app import celery_app
from app.workers.dispatch import enqueue_search_index

PREFIX = "app.modules.ranking.tasks."
log = get_logger(__name__)


def _run(fn: Any) -> Any:
    async def _inner() -> Any:
        sm, engine = worker_sessionmaker()
        try:
            async with sm() as s:
                result = await fn(s)
                await s.commit()
                return result
        finally:
            await engine.dispose()

    return asyncio.run(_inner())


@celery_app.task(name=PREFIX + "refresh_product_stats")  # type: ignore[untyped-decorator]
def refresh_product_stats_task() -> int:
    """Refresh 30d engagement stats and keep daily analytics rollups warm."""

    async def _go(s: Any) -> int:
        n = await refresh_product_stats(s)
        await rollup_daily(s, 2)
        return n

    result: int = _run(_go)
    return result


@celery_app.task(name=PREFIX + "recompute_rankings")  # type: ignore[untyped-decorator]
def recompute_rankings(category_path: str | None = None) -> dict[str, int]:
    async def _go(s: Any) -> tuple[int, list[Any]]:
        run, changed = await RankingEngine(s).recompute_all(category_path=category_path)
        return run.rows, changed

    total, changed = _run(_go)
    enqueue_search_index(changed)  # only products whose score moved
    if changed:
        notify_website_revalidate([CATALOG])
    return {"products": total, "changed": len(changed)}


@celery_app.task(name=PREFIX + "train_ranking_model")  # type: ignore[untyped-decorator]
def train_ranking_model() -> dict[str, Any]:
    """Weekly retrain. Promoted automatically only if the admin turned auto_update on."""

    async def _go(s: Any) -> tuple[str, bool]:
        run = await ml.train(s)
        return run.status, await ml.promote_if_auto(s, run)

    status, promoted = _run(_go)
    if promoted:
        recompute_rankings.delay()
    return {"status": status, "promoted": promoted}


@celery_app.task(name=PREFIX + "compute_related")  # type: ignore[untyped-decorator]
def compute_related_task() -> int:
    result: int = _run(compute_related)
    return result


@celery_app.task(name=PREFIX + "rollup_daily")  # type: ignore[untyped-decorator]
def rollup_daily_task(days: int = 2) -> int:
    async def _go(s: Any) -> int:
        return await rollup_daily(s, days)

    result: int = _run(_go)
    return result


@celery_app.task(name=PREFIX + "prune_refresh_tokens")  # type: ignore[untyped-decorator]
def prune_refresh_tokens_task() -> int:
    result: int = _run(prune_refresh_tokens)
    return result


@celery_app.task(name=PREFIX + "check_disk")  # type: ignore[untyped-decorator]
def check_disk_task() -> dict[str, Any]:
    """Warn on full disks; if critical, free half of the (disposable) image cache."""
    critical = check_disk()
    if not critical:
        return {"critical": 0}

    async def _free(s: Any) -> dict[str, int]:
        settings = await load_image_settings(s)
        cache = ImageCache(s, get_storage(), settings)
        usage = await cache.usage_bytes()
        emergency = settings.model_copy(update={"cache_max_gb": max(usage / 2, 1) / 1024**3})
        result = await ImageCache(s, get_storage(), emergency).cleanup()
        return asdict(result)

    freed = _run(_free)
    log.error("disk_critical_cache_evicted", **freed)
    return {"critical": len(critical), **freed}


@celery_app.task(name=PREFIX + "apply_retention")  # type: ignore[untyped-decorator]
def apply_retention_task() -> dict[str, int]:
    """Deletes expired rows per RETENTION_* settings (all 0 = keep forever = no-op)."""

    async def _go() -> dict[str, int]:
        sm, engine = worker_sessionmaker()
        try:
            async with sm() as s:
                return await apply_retention(s)  # commits per batch itself
        finally:
            await engine.dispose()

    return asyncio.run(_go())
