"""Periodic maintenance jobs: engagement stats, ranking, recommendations, rollups, token pruning
(queue: default)."""

import asyncio
from typing import Any

from app.core.db import worker_sessionmaker
from app.modules.analytics.rollup import rollup_daily
from app.modules.ranking.engine import RankingEngine
from app.modules.recommendations.jobs import compute_related
from app.modules.tracking.stats import refresh_product_stats
from app.modules.users.service import prune_refresh_tokens
from app.workers.celery_app import celery_app
from app.workers.dispatch import enqueue_search_index

PREFIX = "app.modules.ranking.tasks."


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
    result: int = _run(refresh_product_stats)
    return result


@celery_app.task(name=PREFIX + "recompute_rankings")  # type: ignore[untyped-decorator]
def recompute_rankings(category_path: str | None = None) -> dict[str, int]:
    async def _go(s: Any) -> tuple[int, list[Any]]:
        run, changed = await RankingEngine(s).recompute_all(category_path=category_path)
        return run.rows, changed

    total, changed = _run(_go)
    enqueue_search_index(changed)  # only products whose score moved
    return {"products": total, "changed": len(changed)}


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
