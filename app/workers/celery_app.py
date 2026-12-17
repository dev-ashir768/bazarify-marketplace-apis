"""Celery app. Separate queues so image work never blocks provider sync (SRS 19)."""

from typing import Any

from celery import Celery
from celery.signals import task_failure, task_retry
from kombu import Queue  # type: ignore[attr-defined]

import app.models  # noqa: F401 - load every model so FKs across modules resolve
from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger

settings = get_settings()
configure_logging(json_logs=settings.is_production)
log = get_logger("celery")


@task_failure.connect  # type: ignore[untyped-decorator]
def _on_failure(
    sender: Any = None, task_id: str | None = None, exception: BaseException | None = None, **_: Any
) -> None:
    # Structured, greppable record of every failed task.
    log.error("task_failed", task=getattr(sender, "name", None), task_id=task_id, error=repr(exception)[:500])


@task_retry.connect  # type: ignore[untyped-decorator]
def _on_retry(sender: Any = None, reason: Any = None, **_: Any) -> None:
    log.warning("task_retry", task=getattr(sender, "name", None), reason=str(reason)[:300])


celery_app = Celery("marketplace", broker=str(settings.redis_url), backend=str(settings.redis_url))
celery_app.conf.update(
    task_queues=[Queue(q) for q in ("default", "sync", "images", "search")],  # type: ignore[no-untyped-call]
    task_default_queue="default",
    task_routes={
        "app.modules.providers.*": {"queue": "sync"},
        "app.modules.catalog.*": {"queue": "sync"},
        "app.modules.orders.*": {"queue": "sync"},
        "app.modules.pricing.*": {"queue": "sync"},
        "app.modules.sources.*": {"queue": "sync"},
        "app.modules.images.*": {"queue": "images"},
        "app.modules.search.*": {"queue": "search"},
    },
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    beat_schedule={
        # Checks every provider's schedule and enqueues full/incremental jobs that are due.
        "schedule-due-syncs": {
            "task": "app.modules.providers.tasks.schedule_due_syncs",
            "schedule": 300.0,
        },
        # Safety net: normalizes raw products left unconsumed (e.g. after a worker crash).
        "normalize-pending": {
            "task": "app.modules.catalog.tasks.normalize_pending",
            "schedule": 600.0,
        },
        # Email outbox (also kicked right after commits).
        "email-outbox": {"task": "app.modules.notifications.tasks.send_pending", "schedule": 20.0},
        # Vendor order statuses (and re-dispatch of lost submissions).
        "vendor-order-sync": {"task": "app.modules.orders.tasks.sync_vendor_orders", "schedule": 300.0},
        # Engagement aggregates (popularity, trending) from tracked events.
        "product-stats": {"task": "app.modules.ranking.tasks.refresh_product_stats", "schedule": 900.0},
        # Disk usage thresholds (frees image cache when critical).
        "check-disk": {"task": "app.modules.ranking.tasks.check_disk", "schedule": 900.0},
        # Data retention (no-op until RETENTION_* days are configured).
        "data-retention": {"task": "app.modules.ranking.tasks.apply_retention", "schedule": 24 * 3600.0},
        # Remove long-expired refresh tokens.
        "prune-refresh-tokens": {
            "task": "app.modules.ranking.tasks.prune_refresh_tokens",
            "schedule": 24 * 3600.0,
        },
        # Daily analytics rollup (today + 2 previous days, idempotent).
        "analytics-rollup": {"task": "app.modules.ranking.tasks.rollup_daily", "schedule": 3600.0},
        # Full ranking recompute (stats, freshness, price position change continuously).
        "ranking-recompute": {"task": "app.modules.ranking.tasks.recompute_rankings", "schedule": 3600.0},
        # Retrain the learned ranking signal (only used if an admin activated it).
        "ranking-ml-train": {
            "task": "app.modules.ranking.tasks.train_ranking_model",
            "schedule": 7 * 24 * 3600.0,
        },
        # "Also viewed" co-occurrence recommendations.
        "related-recommendations": {
            "task": "app.modules.ranking.tasks.compute_related",
            "schedule": 6 * 3600.0,
        },
        # SRS 8.5: expire + LRU-evict the image cache every 6 hours.
        "image-cache-cleanup": {
            "task": "app.modules.images.tasks.cleanup_cache",
            "schedule": 6 * 3600.0,
        },
        # Safety net for batched indexing (normally flushed ~5 s after changes).
        # Vendor directories (Orio): new vendors/stores/product counts, once a day.
        "vendor-sources-refresh": {"task": "app.modules.sources.tasks.refresh_all", "schedule": 24 * 3600.0},
        "search-flush": {"task": "app.modules.search.tasks.flush_pending_index", "schedule": 300.0},
        # Safety net: full rebuild + atomic alias swap, so the index never drifts for long.
        "search-reindex": {
            "task": "app.modules.search.tasks.reindex_all",
            "schedule": 24 * 3600.0,
        },
        # Keep small/medium copies of every live product image ready (no full-size fallbacks).
        "image-warm-shelf": {
            "task": "app.modules.images.tasks.warm_shelf_images",
            "schedule": 3600.0,
        },
        # Re-check provider image URLs (conditional GET) for changes / expiry.
        "image-revalidate": {
            "task": "app.modules.images.tasks.revalidate_images",
            "schedule": 24 * 3600.0,
        },
    },
)
celery_app.autodiscover_tasks(
    [
        "app.modules.providers",
        "app.modules.catalog",
        "app.modules.images",
        "app.modules.search",
        "app.modules.ranking",
        "app.modules.orders",
        "app.modules.notifications",
        "app.modules.sources",
    ]
)
