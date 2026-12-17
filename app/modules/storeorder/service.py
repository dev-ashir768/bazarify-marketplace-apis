import time

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.modules.storeorder.models import StoreOrder
from app.modules.stores.models import Store

_TTL_S = 30.0
_cache: tuple[float, list[str]] | None = None


def clear_store_order_cache() -> None:
    global _cache
    _cache = None


async def store_order(session: AsyncSession) -> list[str]:
    """Store slugs in the admin's order; cached briefly because browse requests ask every time."""
    global _cache
    if _cache and time.monotonic() - _cache[0] < _TTL_S:
        return _cache[1]
    slugs = list(await session.scalars(select(StoreOrder.slug).order_by(StoreOrder.position)))
    _cache = (time.monotonic(), slugs)
    return slugs


async def save_store_order(session: AsyncSession, slugs: list[str]) -> list[str]:
    slugs = list(dict.fromkeys(s.strip() for s in slugs if s.strip()))
    known = set(await session.scalars(select(Store.slug).where(Store.slug.in_(slugs)))) if slugs else set()
    if missing := [s for s in slugs if s not in known]:
        raise AppError(f"Unknown store: {missing[0]}")
    await session.execute(delete(StoreOrder))
    session.add_all(StoreOrder(slug=s, position=i) for i, s in enumerate(slugs))
    await session.flush()
    clear_store_order_cache()
    return slugs
