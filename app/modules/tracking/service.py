import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.catalog.models import Product, ProductStatus
from app.modules.tracking.models import (
    EventSource,
    EventType,
    ProductEvent,
    RecentlyViewed,
    SearchEvent,
    Wishlist,
)
from app.modules.tracking.schemas import EventIn

RECENTLY_VIEWED_KEEP = 50
TRACKABLE = (ProductStatus.ACTIVE, ProductStatus.INACTIVE)


def owner_key(user_id: uuid.UUID | None, session_id: str | None) -> str | None:
    if user_id:
        return f"u:{user_id}"
    return f"s:{session_id}" if session_id else None


class TrackingService:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def _existing(self, product_ids: Sequence[uuid.UUID]) -> set[uuid.UUID]:
        if not product_ids:
            return set()
        rows = await self.s.scalars(
            select(Product.id).where(Product.id.in_(set(product_ids)), Product.status.in_(TRACKABLE))
        )
        return set(rows)

    async def ingest(
        self, events: Sequence[EventIn], user_id: uuid.UUID | None, session_id: str | None
    ) -> dict[str, int]:
        """Batch insert. Unknown/non-public products are dropped silently (clients may be stale)."""
        known = await self._existing([e.product_id for e in events])
        rows = [
            {
                "event_type": e.event_type,
                "product_id": e.product_id,
                "user_id": user_id,
                "session_id": session_id,
                "source": e.source,
                "context": e.context,
            }
            for e in events
            if e.product_id in known
        ]
        if rows:
            await self.s.execute(insert(ProductEvent), rows)
        viewed = [e.product_id for e in events if e.event_type == EventType.VIEW and e.product_id in known]
        await self._remember_views(owner_key(user_id, session_id), viewed)
        return {"accepted": len(rows), "dropped": len(events) - len(rows)}

    async def record(
        self,
        event_type: EventType,
        product_id: uuid.UUID,
        user_id: uuid.UUID | None,
        session_id: str | None = None,
        source: EventSource | None = None,
        context: dict[str, Any] | None = None,
    ) -> None:
        """Server-side events (wishlist, reviews) so they can't be skipped by the client."""
        self.s.add(
            ProductEvent(
                event_type=event_type,
                product_id=product_id,
                user_id=user_id,
                session_id=session_id,
                source=source,
                context=context or {},
            )
        )

    async def _remember_views(self, owner: str | None, product_ids: list[uuid.UUID]) -> None:
        if not owner or not product_ids:
            return
        stmt = insert(RecentlyViewed).values(
            [{"owner": owner, "product_id": p} for p in dict.fromkeys(product_ids)]
        )
        await self.s.execute(
            stmt.on_conflict_do_update(index_elements=["owner", "product_id"], set_={"viewed_at": func.now()})
        )
        keep = (
            select(RecentlyViewed.product_id)
            .where(RecentlyViewed.owner == owner)
            .order_by(RecentlyViewed.viewed_at.desc())
            .limit(RECENTLY_VIEWED_KEEP)
        )
        await self.s.execute(
            delete(RecentlyViewed).where(
                RecentlyViewed.owner == owner, RecentlyViewed.product_id.not_in(keep)
            )
        )

    async def recently_viewed(self, owner: str | None, limit: int) -> list[uuid.UUID]:
        if not owner:
            return []
        rows = await self.s.scalars(
            select(RecentlyViewed.product_id)
            .where(RecentlyViewed.owner == owner)
            .order_by(RecentlyViewed.viewed_at.desc())
            .limit(limit)
        )
        return list(rows)

    async def record_search(
        self,
        query: str | None,
        filters: dict[str, Any],
        results_count: int,
        user_id: uuid.UUID | None,
        session_id: str | None,
    ) -> uuid.UUID:
        event = SearchEvent(
            id=uuid.uuid4(),
            query=query,
            normalized_query=" ".join(query.lower().split()) if query else None,
            filters=filters,
            results_count=results_count,
            user_id=user_id,
            session_id=session_id,
        )
        self.s.add(event)
        await self.s.flush()
        return event.id

    # Wishlist ----------------------------------------------------------------
    async def wishlist_ids(self, user_id: uuid.UUID) -> list[uuid.UUID]:
        rows = await self.s.scalars(
            select(Wishlist.product_id)
            .where(Wishlist.user_id == user_id)
            .order_by(Wishlist.created_at.desc())
        )
        return list(rows)

    async def wishlist_add(self, user_id: uuid.UUID, product_id: uuid.UUID) -> bool:
        if product_id not in await self._existing([product_id]):
            return False
        result = await self.s.execute(
            insert(Wishlist).values(user_id=user_id, product_id=product_id).on_conflict_do_nothing()
        )
        if result.rowcount:  # type: ignore[attr-defined]
            await self.record(EventType.WISHLIST_ADD, product_id, user_id)
        return True

    async def wishlist_remove(self, user_id: uuid.UUID, product_id: uuid.UUID) -> None:
        result = await self.s.execute(
            delete(Wishlist).where(Wishlist.user_id == user_id, Wishlist.product_id == product_id)
        )
        if result.rowcount:  # type: ignore[attr-defined]
            await self.record(EventType.WISHLIST_REMOVE, product_id, user_id)
