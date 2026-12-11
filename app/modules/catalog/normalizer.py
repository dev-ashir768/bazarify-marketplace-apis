"""Turns stored raw provider products into the canonical catalog (SRS 6, 7).

For every raw product whose payload or presence changed since it was last normalized:

  removed from provider -> deactivate its offers (stock_status = discontinued)
  otherwise             -> adapter.normalize(payload) -> for each variant:
      known offer         -> update price/stock (+history), refresh variant/product content
      new, same raw       -> new variant on the product this raw already maps to
      new, matched >= auto threshold   -> attach offer to the existing variant
      new, matched >= review threshold -> new product + pending MatchCandidate for admin
      new, no match       -> new product

Content (title, description, brand, ...) is only written by the product's content provider and
never for fields an admin has locked. Batches run under one global advisory lock so concurrent
normalizers can't create the same new product twice.
"""

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from pydantic import ValidationError
from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.text import normalize_code, slugify
from app.modules.catalog.matching import MatchSubject, score
from app.modules.catalog.models import MatchCandidate, Product, ProductOffer, ProductVariant
from app.modules.catalog.repository import CatalogRepository
from app.modules.pricing.service import apply_offer_state, deactivate_offer, record_history
from app.modules.providers.adapters.base import ProviderAdapter
from app.modules.providers.models import Provider, ProviderRawProduct
from app.modules.providers.normalized import NormalizedProduct, NormalizedVariant
from app.modules.providers.sync_engine import build_adapter
from app.modules.stores.models import StoreStatus
from app.modules.stores.service import StoreResolver, sync_provider_stores

log = get_logger(__name__)

NORMALIZE_LOCK_KEY = 7_204_311  # arbitrary constant for pg_advisory_xact_lock


@dataclass
class NormalizeStats:
    processed: int = 0
    products_created: int = 0
    offers_created: int = 0
    offers_updated: int = 0
    offers_deactivated: int = 0
    auto_matched: int = 0
    review_candidates: int = 0
    errors: int = 0
    stores_created: int = 0
    stores_closed: int = 0
    touched_products: set[uuid.UUID] = field(default_factory=set)

    def as_dict(self) -> dict[str, int]:
        return {k: v for k, v in self.__dict__.items() if isinstance(v, int)}


@dataclass(slots=True)
class _Match:
    variant: ProductVariant
    product: Product
    confidence: float
    reasons: dict[str, Any]


class Normalizer:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], batch_size: int = 200) -> None:
        self.sessionmaker = sessionmaker
        self.batch_size = batch_size
        s = get_settings()
        self.auto_threshold = s.match_auto_threshold
        self.review_threshold = s.match_review_threshold

    async def _sync_stores(self, provider_id: uuid.UUID, stats: NormalizeStats) -> None:
        """Providers that host several stores: refresh them first so offers can be linked."""
        async with self.sessionmaker() as s:
            provider = await s.get(Provider, provider_id)
            if provider is None:
                return
            adapter = await build_adapter(s, provider)
            try:
                if not adapter.supports_stores:
                    return
                result = await sync_provider_stores(s, provider_id, await adapter.list_stores())
                await s.commit()
            except Exception as exc:  # stores are secondary: never block product updates
                log.warning("store_sync_failed", provider_id=str(provider_id), error=repr(exc)[:300])
                return
            finally:
                await adapter.aclose()
        stats.stores_created += result.created
        stats.stores_closed += result.closed
        stats.touched_products |= result.touched_products

    async def run(self, provider_id: uuid.UUID) -> NormalizeStats:
        stats = NormalizeStats()
        await self._sync_stores(provider_id, stats)
        while True:
            async with self.sessionmaker() as s:
                await s.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": NORMALIZE_LOCK_KEY})
                provider = await s.get(Provider, provider_id)
                if provider is None:
                    return stats
                raws = (
                    await s.scalars(
                        select(ProviderRawProduct)
                        .where(
                            ProviderRawProduct.provider_id == provider_id,
                            or_(
                                ProviderRawProduct.normalized_hash.is_distinct_from(
                                    ProviderRawProduct.payload_hash
                                ),
                                ProviderRawProduct.normalized_present.is_distinct_from(
                                    ProviderRawProduct.is_present
                                ),
                            ),
                        )
                        .order_by(ProviderRawProduct.id)
                        .limit(self.batch_size)
                    )
                ).all()
                if not raws:
                    return stats
                adapter = await build_adapter(s, provider)
                try:
                    now = await s.scalar(select(func.now()))
                    assert now is not None
                    batch = _Batch(s, provider, adapter, now, self, stats)
                    for raw in raws:
                        await batch.process(raw)
                    await CatalogRepository(s).refresh_aggregates(stats.touched_products)
                    await s.commit()
                finally:
                    await adapter.aclose()
            log.info("normalize_batch_done", provider_id=str(provider_id), **stats.as_dict())


class _Batch:
    def __init__(
        self,
        session: AsyncSession,
        provider: Provider,
        adapter: ProviderAdapter,
        now: datetime,
        cfg: Normalizer,
        stats: NormalizeStats,
    ) -> None:
        self.s = session
        self.repo = CatalogRepository(session)
        self.provider = provider
        self.adapter = adapter
        self.now = now
        self.cfg = cfg
        self.stats = stats
        self.stores = StoreResolver(session, provider.id)

    async def process(self, raw: ProviderRawProduct) -> None:
        self.stats.processed += 1
        offers = await self.repo.offers_for_raw(raw.id)
        try:
            if not raw.is_present:
                await self._deactivate(offers)
            else:
                async with self.s.begin_nested():  # one bad product must not poison the batch
                    norm = self.adapter.normalize(raw.external_id, raw.payload)
                    await self._upsert(raw, norm, offers)
            raw.normalize_error = None
        except (ValidationError, ValueError, KeyError, TypeError) as exc:
            self.stats.errors += 1
            raw.normalize_error = f"{type(exc).__name__}: {exc}"[:2000]
            log.warning("normalize_failed", raw_id=str(raw.id), error=raw.normalize_error)
        raw.normalized_hash = raw.payload_hash
        raw.normalized_present = raw.is_present

    async def _deactivate(self, offers: list[ProductOffer]) -> None:
        for offer in offers:
            if deactivate_offer(self.s, offer, self.now):
                self.stats.offers_deactivated += 1
                variant = await self.repo.get_variant(offer.variant_id)
                if variant:
                    self.stats.touched_products.add(variant.product_id)

    async def _upsert(
        self, raw: ProviderRawProduct, norm: NormalizedProduct, offers: list[ProductOffer]
    ) -> None:
        by_variant_id = {o.external_variant_id: o for o in offers}
        product: Product | None = None
        if offers:
            v = await self.repo.get_variant(offers[0].variant_id)
            product = await self.repo.get_product(v.product_id) if v else None

        # Pass 1: match brand-new variants (only when this raw isn't mapped to a product yet).
        matches: dict[str, _Match | None] = {}
        for nv in norm.variants:
            if nv.external_variant_id not in by_variant_id and product is None:
                matches[nv.external_variant_id] = await self._best_match(norm, nv)
        if product is None:
            auto = next((m for m in matches.values() if m and m.confidence >= self.cfg.auto_threshold), None)
            product = auto.product if auto else None

        created_product = False
        if product is None:
            product = await self._create_product(norm)
            created_product = True
        if product.content_provider_id in (None, self.provider.id):
            await self._apply_content(product, norm)

        for position, nv in enumerate(norm.variants):
            offer = by_variant_id.get(nv.external_variant_id)
            if offer is not None:
                await self._update_offer(offer, nv, norm, product)
                continue
            m = matches.get(nv.external_variant_id)
            if m and m.confidence >= self.cfg.auto_threshold and m.product.id == product.id:
                variant = m.variant
                self.stats.auto_matched += 1
            else:
                variant = await self.repo.add_variant(_new_variant(product.id, nv, position))
            offer = await self._create_offer(raw, norm, nv, variant)
            if m and self.cfg.review_threshold <= m.confidence < self.cfg.auto_threshold and created_product:
                await self.repo.add_match_candidate(
                    MatchCandidate(
                        offer_id=offer.id,
                        target_variant_id=m.variant.id,
                        confidence=m.confidence,
                        reasons=m.reasons,
                    )
                )
                self.stats.review_candidates += 1

        # Variants the provider no longer lists.
        listed = {nv.external_variant_id for nv in norm.variants}
        for ext_vid, offer in by_variant_id.items():
            if ext_vid not in listed and deactivate_offer(self.s, offer, self.now):
                self.stats.offers_deactivated += 1
        self.stats.touched_products.add(product.id)

    async def _apply_store(self, offer: ProductOffer) -> None:
        """Link the offer to its store; offers of hidden/closed stores stay off."""
        store = await self.stores.get(offer.store_external_id)
        offer.store_id = store.id if store else None
        blocked = store is not None and store.status != StoreStatus.ACTIVE
        offer.store_blocked = blocked
        if blocked:
            offer.is_active = False

    async def _best_match(self, norm: NormalizedProduct, nv: NormalizedVariant) -> _Match | None:
        rows = await self.repo.find_match_candidates(
            barcode=nv.barcode, sku=nv.sku, title=norm.title, exclude_provider_id=self.provider.id
        )
        subject = MatchSubject(
            title=_variant_title(norm.title, nv),
            brand=norm.brand,
            sku=nv.sku,
            barcode=nv.barcode,
            options=nv.options,
        )
        best: _Match | None = None
        for variant, product, brand_name in rows:
            cand = MatchSubject(
                title=_variant_title(product.title, variant),
                brand=brand_name,
                sku=variant.sku,
                barcode=variant.barcode,
                options=variant.options,
            )
            result = score(subject, cand)
            if best is None or result.confidence > best.confidence:
                best = _Match(variant, product, result.confidence, result.reasons)
        return best if best and best.confidence >= self.cfg.review_threshold else None

    async def _create_product(self, norm: NormalizedProduct) -> Product:
        self.stats.products_created += 1
        product = Product(
            id=uuid.uuid4(),
            slug=f"{slugify(norm.title, 300)}-{uuid.uuid4().hex[:6]}",
            title=norm.title,
            content_provider_id=self.provider.id,
            locked_fields=[],
            attributes={},
            specifications={},
        )
        return await self.repo.add_product(product)

    async def _apply_content(self, product: Product, norm: NormalizedProduct) -> None:
        locked = set(product.locked_fields or [])
        brand = await self.repo.get_or_create_brand(norm.brand) if norm.brand else None
        category = await self.repo.get_or_create_category_path(norm.category_path)
        category_id = category.id if category else None
        if category_id is None:  # vendor sent none: the store's default category
            store = await self.stores.get(norm.store_external_id)
            category_id = store.default_category_id if store else None
        values: dict[str, Any] = {
            "title": norm.title,
            "description": norm.description,
            "brand_id": brand.id if brand else None,
            "category_id": category_id,
            "attributes": norm.attributes,
            "specifications": norm.specifications,
            "weight_grams": norm.weight_grams,
        }
        for key, value in values.items():
            if key not in locked:
                setattr(product, key, value)
        product.dimensions_cm = norm.dimensions_cm
        product.content_provider_id = self.provider.id

    async def _create_offer(
        self, raw: ProviderRawProduct, norm: NormalizedProduct, nv: NormalizedVariant, variant: ProductVariant
    ) -> ProductOffer:
        offer = ProductOffer(
            id=uuid.uuid4(),
            provider_id=self.provider.id,
            variant_id=variant.id,
            raw_product_id=raw.id,
            external_product_id=raw.external_id,
            external_variant_id=nv.external_variant_id,
            provider_sku=nv.sku,
            store_external_id=norm.store_external_id,
            store_id=None,
            image_urls=[str(u) for u in norm.image_urls],
            is_active=True,
            last_synced_at=self.now,
        )
        await self._apply_store(offer)
        price, stock = apply_offer_state(self.s, offer, nv, self.now, is_new=True)
        self.s.add(offer)
        await self.s.flush()
        record_history(self.s, offer, price=price, stock=stock)
        self.stats.offers_created += 1
        return offer

    async def _update_offer(
        self, offer: ProductOffer, nv: NormalizedVariant, norm: NormalizedProduct, product: Product
    ) -> None:
        price, stock = apply_offer_state(self.s, offer, nv, self.now, is_new=False)
        reactivated = not offer.is_active
        offer.is_active = True
        offer.provider_sku = nv.sku
        offer.store_external_id = norm.store_external_id
        await self._apply_store(offer)
        offer.image_urls = [str(u) for u in norm.image_urls]
        offer.last_synced_at = self.now
        record_history(self.s, offer, price=price, stock=stock or reactivated)
        if price or stock or reactivated:
            self.stats.offers_updated += 1
        if product.content_provider_id == self.provider.id:
            variant = await self.repo.get_variant(offer.variant_id)
            if variant and variant.product_id == product.id:
                variant.sku, variant.barcode = nv.sku, normalize_code(nv.barcode)
                variant.title, variant.options = nv.title, nv.options


def _new_variant(product_id: uuid.UUID, nv: NormalizedVariant, position: int) -> ProductVariant:
    return ProductVariant(
        id=uuid.uuid4(),
        product_id=product_id,
        title=nv.title,
        sku=nv.sku,
        barcode=normalize_code(nv.barcode),
        options=nv.options,
        position=position,
    )


def _variant_title(title: str, v: NormalizedVariant | ProductVariant) -> str:
    opts = " ".join(f"{k} {val}" for k, val in sorted((v.options or {}).items()))
    return f"{title} {opts}".strip()
