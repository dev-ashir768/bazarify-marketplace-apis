from datetime import UTC, datetime, timedelta

from app.modules.providers.models import Provider, SyncType
from app.modules.providers.service import _due_sync_type

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


def _p(full_ago: timedelta | None, inc_ago: timedelta | None = None) -> Provider:
    return Provider(
        sync_interval_minutes=60,
        full_sync_interval_hours=24,
        last_full_sync_at=NOW - full_ago if full_ago is not None else None,
        last_incremental_sync_at=NOW - inc_ago if inc_ago is not None else None,
    )


def test_never_synced_needs_full() -> None:
    assert _due_sync_type(_p(None), NOW) == SyncType.FULL


def test_full_expired_needs_full() -> None:
    assert _due_sync_type(_p(timedelta(hours=25)), NOW) == SyncType.FULL


def test_incremental_due() -> None:
    assert _due_sync_type(_p(timedelta(hours=3), timedelta(minutes=61)), NOW) == SyncType.INCREMENTAL


def test_nothing_due() -> None:
    assert _due_sync_type(_p(timedelta(hours=3), timedelta(minutes=10)), NOW) is None
