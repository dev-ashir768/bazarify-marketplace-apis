"""Store sync from providers, offer linking, and visibility.

Offers of a non-active store, or of an inactive vendor, are switched off with `store_blocked = true`,
so reopening the store (or re-activating the vendor) restores exactly those offers (offers that are
off for other reasons - e.g. the vendor removed the product - stay off).
"""

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.text import slugify
from app.modules.catalog.models import Product, ProductOffer, ProductStatus, ProductVariant
from app.modules.catalog.repository import CatalogRepository
from app.modules.providers.models import Provider
from app.modules.providers.normalized import NormalizedStore
from app.modules.stores.models import ProviderStoreMapping, Store, StoreStatus

SYNCED_FIELDS = ("name", "city", "description", "logo_url")


@dataclass(slots=True)
class StoreSyncStats:
    created: int = 0
    updated: int = 0
    closed: int = 0
    reopened: int = 0
    touched_products: set[uuid.UUID] = field(default_factory=set)


async def sync_provider_stores(
    session: AsyncSession, provider_id: uuid.UUID, stores: Sequence[NormalizedStore]
) -> StoreSyncStats:
    stats = StoreSyncStats()
    mappings = {
        m.external_store_id: m
        for m in await session.scalars(
            select(ProviderStoreMapping).where(ProviderStoreMapping.provider_id == provider_id)
        )
    }
    seen: set[str] = set()
    changed_stores: set[uuid.UUID] = set()
    for ns in {s.external_id: s for s in stores}.values():  # last one wins on duplicate ids
        seen.add(ns.external_id)
        values: dict[str, Any] = {
            "name": ns.name,
            "city": ns.city,
            "description": ns.description,
            "logo_url": str(ns.logo_url) if ns.logo_url else None,
        }
        mapping = mappings.get(ns.external_id)
        if mapping is None:
            new_store = Store(
                id=uuid.uuid4(),
                slug=f"{slugify(ns.name, 200)}-{uuid.uuid4().hex[:6]}",
                status=StoreStatus.ACTIVE,
                locked_fields=[],
                **values,
            )
            session.add(new_store)
            await session.flush()
            session.add(
                ProviderStoreMapping(
                    provider_id=provider_id,
                    external_store_id=ns.external_id,
                    store_id=new_store.id,
                    payload=ns.model_dump(mode="json"),
                )
            )
            stats.created += 1
            continue
        existing = await session.get(Store, mapping.store_id)
        assert existing is not None
        locked = set(existing.locked_fields or [])
        for k, v in values.items():
            if k not in locked and getattr(existing, k) != v:
                setattr(existing, k, v)
                stats.updated += 1
        mapping.payload = ns.model_dump(mode="json")
        mapping.last_seen_at = func.now()
        if not mapping.is_present:
            mapping.is_present = True
        if existing.status == StoreStatus.CLOSED:
            existing.status = StoreStatus.ACTIVE
            stats.reopened += 1
            changed_stores.add(existing.id)
    for ext_id, mapping in mappings.items():
        if ext_id not in seen and mapping.is_present:
            mapping.is_present = False
            gone = await session.get(Store, mapping.store_id)
            if gone is not None and gone.status == StoreStatus.ACTIVE:
                gone.status = StoreStatus.CLOSED
                stats.closed += 1
                changed_stores.add(gone.id)
    await session.flush()
    stats.touched_products |= await link_offers(session, provider_id)
    stats.touched_products |= await apply_visibility(session, changed_stores)
    return stats


async def link_offers(session: AsyncSession, provider_id: uuid.UUID) -> set[uuid.UUID]:
    """Point offers at their store (offers synced before their store existed get linked here)."""
    m = ProviderStoreMapping
    rows = await session.execute(
        update(ProductOffer)
        .where(
            ProductOffer.provider_id == provider_id,
            m.provider_id == ProductOffer.provider_id,
            m.external_store_id == ProductOffer.store_external_id,
            ProductOffer.store_id.is_distinct_from(m.store_id),
        )
        .values(store_id=m.store_id)
        .returning(ProductOffer.variant_id, ProductOffer.store_id)
    )
    linked = rows.all()
    stores = {r.store_id for r in linked}
    touched = await _products_of_variants(session, [r.variant_id for r in linked])
    return touched | await apply_visibility(session, stores)


async def apply_visibility(
    session: AsyncSession,
    store_ids: Iterable[uuid.UUID] = (),
    provider_ids: Iterable[uuid.UUID] = (),
) -> set[uuid.UUID]:
    """Block offers whose store is hidden/closed or whose vendor is inactive; unblock the rest.

    Scope is every offer of the given stores and vendors. Returns touched products."""
    sids, pids = list(set(store_ids)), list(set(provider_ids))
    if not sids and not pids:
        return set()
    in_scope = or_(ProductOffer.store_id.in_(sids), ProductOffer.provider_id.in_(pids))
    store_off = exists(
        select(Store.id).where(Store.id == ProductOffer.store_id, Store.status != StoreStatus.ACTIVE)
    )
    vendor_off = exists(
        select(Provider.id).where(Provider.id == ProductOffer.provider_id, Provider.is_active.is_(False))
    )
    hidden = or_(store_off, vendor_off)
    blocked = await session.execute(
        update(ProductOffer)
        .where(in_scope, ProductOffer.is_active.is_(True), hidden)
        .values(is_active=False, store_blocked=True)
        .returning(ProductOffer.variant_id)
        .execution_options(synchronize_session=False)
    )
    unblocked = await session.execute(
        update(ProductOffer)
        .where(in_scope, ProductOffer.store_blocked.is_(True), ~hidden)
        .values(is_active=True, store_blocked=False)
        .returning(ProductOffer.variant_id)
        .execution_options(synchronize_session=False)
    )
    variants = [r[0] for r in blocked.all()] + [r[0] for r in unblocked.all()]
    touched = await _products_of_variants(session, variants)
    await CatalogRepository(session).refresh_aggregates(touched)
    return touched


async def _products_of_variants(session: AsyncSession, variant_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    if not variant_ids:
        return set()
    rows = await session.scalars(
        select(ProductVariant.product_id).where(ProductVariant.id.in_(set(variant_ids)))
    )
    return set(rows)


class StoreResolver:
    """Per-batch cache: (provider, external store id) -> Store, for the normalizer."""

    def __init__(self, session: AsyncSession, provider_id: uuid.UUID) -> None:
        self.s = session
        self.provider_id = provider_id
        self._cache: dict[str, Store | None] = {}

    async def get(self, external_store_id: str | None) -> Store | None:
        if not external_store_id:
            return None
        if external_store_id not in self._cache:
            self._cache[external_store_id] = await self.s.scalar(
                select(Store)
                .join(ProviderStoreMapping, ProviderStoreMapping.store_id == Store.id)
                .where(
                    ProviderStoreMapping.provider_id == self.provider_id,
                    ProviderStoreMapping.external_store_id == external_store_id,
                )
            )
        return self._cache[external_store_id]


async def set_hidden(session: AsyncSession, store: Store, hidden: bool) -> set[uuid.UUID]:
    if hidden:
        store.status = StoreStatus.HIDDEN
    elif store.status == StoreStatus.HIDDEN:
        present = await session.scalar(
            select(func.count()).where(
                ProviderStoreMapping.store_id == store.id, ProviderStoreMapping.is_present.is_(True)
            )
        )
        store.status = StoreStatus.ACTIVE if present else StoreStatus.CLOSED
    await session.flush()
    return await apply_visibility(session, [store.id])


def unlocked(query: Any, field: str) -> Any:
    """Products whose `field` an admin hasn't set by hand."""
    return query.where(~Product.locked_fields.contains([field]), Product.status != ProductStatus.MERGED)


def _in_store(store_id: uuid.UUID) -> Any:
    return (
        select(ProductVariant.product_id)
        .join(ProductOffer, ProductOffer.variant_id == ProductVariant.id)
        .where(ProductOffer.store_id == store_id)
    )


async def apply_default_category(
    session: AsyncSession, store: Store, previous: uuid.UUID | None
) -> set[uuid.UUID]:
    """After a store's default category changes: its products without a hand-set category move to
    the new one (or, when cleared, leave the old default). Returns the product ids changed."""
    query = unlocked(update(Product).where(Product.id.in_(_in_store(store.id))), "category_id")
    if store.default_category_id is None:
        if previous is None:
            return set()
        query = query.where(Product.category_id == previous)
    else:
        query = query.where(Product.category_id.is_distinct_from(store.default_category_id))
    rows = await session.execute(
        query.values(category_id=store.default_category_id)
        .returning(Product.id)
        .execution_options(synchronize_session=False)
    )
    return {r[0] for r in rows}
