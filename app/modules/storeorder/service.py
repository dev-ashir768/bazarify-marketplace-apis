import time
from dataclasses import dataclass, field

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.modules.catalog.models import Product
from app.modules.storeorder.models import StoreOrder
from app.modules.stores.models import Store

_TTL_S = 30.0
MAX_FEATURED_PER_STORE = 30


@dataclass(frozen=True, slots=True)
class Lineup:
    order: list[str] = field(default_factory=list)  # store slugs, leading first
    featured: dict[str, list[str]] = field(default_factory=dict)  # slug -> product ids that lead in it


_cache: tuple[float, Lineup] | None = None


def clear_store_order_cache() -> None:
    global _cache
    _cache = None


async def lineup(session: AsyncSession) -> Lineup:
    """The admin's store order and featured products; cached briefly because browse asks every time."""
    global _cache
    if _cache and time.monotonic() - _cache[0] < _TTL_S:
        return _cache[1]
    rows = (await session.execute(select(StoreOrder).order_by(StoreOrder.position))).scalars().all()
    result = Lineup(
        [r.slug for r in rows], {r.slug: list(r.product_ids or []) for r in rows if r.product_ids}
    )
    _cache = (time.monotonic(), result)
    return result


async def store_order(session: AsyncSession) -> list[str]:
    return (await lineup(session)).order


async def save_store_order(session: AsyncSession, items: list[tuple[str, list[str]]]) -> None:
    """`items`: (store slug, featured product ids) in the order the stores should lead."""
    seen: dict[str, list[str]] = {}
    for slug, ids in items:
        slug = slug.strip()
        if slug and slug not in seen:
            seen[slug] = list(dict.fromkeys(i.strip() for i in ids if i.strip()))[:MAX_FEATURED_PER_STORE]
    known = (
        set(await session.scalars(select(Store.slug).where(Store.slug.in_(list(seen))))) if seen else set()
    )
    if missing := [s for s in seen if s not in known]:
        raise AppError(f"Unknown store: {missing[0]}")
    await session.execute(delete(StoreOrder))
    session.add_all(
        StoreOrder(slug=s, position=i, product_ids=ids) for i, (s, ids) in enumerate(seen.items())
    )
    await session.flush()
    clear_store_order_cache()


async def product_titles(session: AsyncSession, ids: set[str]) -> dict[str, str]:
    import uuid

    if not ids:
        return {}
    uuids = []
    for i in ids:
        try:
            uuids.append(uuid.UUID(i))
        except ValueError:
            continue
    rows = await session.execute(select(Product.id, Product.title).where(Product.id.in_(uuids)))
    return {str(i): t for i, t in rows}
