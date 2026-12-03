import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update

from app.core.config import get_settings
from app.modules.system.retention import apply_retention, validate_settings
from app.modules.tracking.models import SearchEvent


async def _searches(sm: Any, marker: str, *, old: int, recent: int) -> None:
    async with sm() as s:
        for _ in range(old + recent):
            s.add(SearchEvent(id=uuid.uuid4(), query=marker, normalized_query=marker, results_count=0))
        await s.flush()
        ids = list(await s.scalars(select(SearchEvent.id).where(SearchEvent.query == marker).limit(old)))
        await s.execute(
            update(SearchEvent)
            .where(SearchEvent.id.in_(ids))
            .values(created_at=func.now() - func.make_interval(0, 0, 0, 100))
        )
        await s.commit()


async def _count(sm: Any, marker: str) -> int:
    async with sm() as s:
        return int(await s.scalar(select(func.count()).where(SearchEvent.query == marker)) or 0)


async def test_keep_forever_by_default(sessionmaker: Any) -> None:
    marker = f"ret-{uuid.uuid4().hex[:6]}"
    await _searches(sessionmaker, marker, old=3, recent=2)
    async with sessionmaker() as s:
        assert await apply_retention(s) == {}
    assert await _count(sessionmaker, marker) == 5


async def test_deletes_only_expired_rows(sessionmaker: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    marker = f"ret-{uuid.uuid4().hex[:6]}"
    await _searches(sessionmaker, marker, old=3, recent=2)
    monkeypatch.setattr(get_settings(), "retention_search_events_days", 30)
    async with sessionmaker() as s:
        result = await apply_retention(s)
    assert result["search_events"] >= 3 and await _count(sessionmaker, marker) == 2


async def test_unsafe_values_are_refused(sessionmaker: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "retention_product_events_days", 10)  # recommendations need 60
    assert any("PRODUCT_EVENTS" in p for p in validate_settings())
    async with sessionmaker() as s:
        assert "product_events" not in await apply_retention(s)


async def test_admin_status(client: AsyncClient, admin_headers: dict[str, str]) -> None:
    r = (await client.get("/api/v1/admin/system/retention", headers=admin_headers)).json()
    assert {p["table"] for p in r["policies"]} >= {"product_events", "search_events", "audit_logs"}
    assert all(p["policy"] == "keep forever" for p in r["policies"]) and r["problems"] == []
