import uuid
from collections.abc import Iterable, Sequence
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import and_, exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.text import normalize_code, slugify
from app.modules.catalog.models import (
    Brand,
    Category,
    MatchCandidate,
    MatchStatus,
    Product,
    ProductOffer,
    ProductStatus,
    ProductVariant,
)
from app.modules.pricing.models import InventoryHistory, PriceHistory
from app.modules.providers.models import Provider
from app.modules.providers.normalized import StockStatus

ProductSort = Literal["newest", "price_asc", "price_desc", "title"]


class CatalogRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # Brands / categories -------------------------------------------------
    async def get_or_create_brand(self, name: str) -> Brand:
        slug = slugify(name)
        await self.session.execute(
            insert(Brand).values(id=uuid.uuid4(), name=name.strip(), slug=slug).on_conflict_do_nothing()
        )
        brand = await self.session.scalar(select(Brand).where(Brand.slug == slug))
        assert brand is not None
        return brand

    async def get_or_create_category_path(self, names: Sequence[str]) -> Category | None:
        parent: Category | None = None
        path = ""
        for name in names:
            name = name.strip()
            if not name:
                continue
            slug = slugify(name)
            path = f"{path}/{slug}" if path else slug
            await self.session.execute(
                insert(Category)
                .values(
                    id=uuid.uuid4(), name=name, slug=slug, path=path, parent_id=parent.id if parent else None
                )
                .on_conflict_do_nothing()
            )
            parent = await self.session.scalar(select(Category).where(Category.path == path))
        return parent

    async def list_brands(self) -> Sequence[Brand]:
        return (await self.session.scalars(select(Brand).order_by(Brand.name))).all()

    async def list_categories(self) -> Sequence[Category]:
        return (await self.session.scalars(select(Category).order_by(Category.path))).all()

    async def get_brand(self, brand_id: uuid.UUID) -> Brand | None:
        return await self.session.get(Brand, brand_id)

    async def get_category(self, category_id: uuid.UUID) -> Category | None:
        return await self.session.get(Category, category_id)

    # Products -------------------------------------------------------------
    async def get_product(self, product_id: uuid.UUID) -> Product | None:
        return await self.session.get(Product, product_id)

    async def get_product_by_slug(self, slug: str) -> Product | None:
        return await self.session.scalar(select(Product).where(Product.slug == slug))

    async def add_product(self, product: Product) -> Product:
        self.session.add(product)
        await self.session.flush()
        return product

    async def add_variant(self, variant: ProductVariant) -> ProductVariant:
        self.session.add(variant)
        await self.session.flush()
        return variant

    async def get_variant(self, variant_id: uuid.UUID) -> ProductVariant | None:
        return await self.session.get(ProductVariant, variant_id)

    async def list_products(
        self,
        *,
        statuses: Sequence[ProductStatus],
        q: str | None = None,
        category_path: str | None = None,
        brand_slug: str | None = None,
        min_price: Decimal | None = None,
        max_price: Decimal | None = None,
        in_stock: bool | None = None,
        provider_id: uuid.UUID | None = None,
        store_id: uuid.UUID | None = None,
        category_id: uuid.UUID | None = None,
        uncategorized: bool = False,
        sort: ProductSort = "newest",
        limit: int = 24,
        offset: int = 0,
    ) -> tuple[Sequence[Product], int]:
        query = select(Product).where(Product.status.in_(statuses))
        if q:
            query = query.where(Product.title.ilike(f"%{q.strip()}%"))
        if category_path:
            query = query.join(Category, Category.id == Product.category_id).where(
                or_(Category.path == category_path, Category.path.startswith(f"{category_path}/"))
            )
        if brand_slug:
            query = query.join(Brand, Brand.id == Product.brand_id).where(Brand.slug == brand_slug)
        if min_price is not None:
            query = query.where(Product.max_price >= min_price)
        if max_price is not None:
            query = query.where(Product.min_price <= max_price)
        if in_stock is not None:
            query = query.where(Product.in_stock.is_(in_stock))
        if provider_id:
            query = query.where(
                exists()
                .where(ProductVariant.product_id == Product.id)
                .where(ProductOffer.variant_id == ProductVariant.id, ProductOffer.provider_id == provider_id)
            )
        if store_id:
            query = query.where(
                exists()
                .where(ProductVariant.product_id == Product.id)
                .where(ProductOffer.variant_id == ProductVariant.id, ProductOffer.store_id == store_id)
            )
        if category_id:
            query = query.where(Product.category_id == category_id)
        if uncategorized:
            query = query.where(Product.category_id.is_(None))
        total = await self.session.scalar(select(func.count()).select_from(query.subquery())) or 0
        order: dict[str, Any] = {
            "newest": Product.created_at.desc(),
            "price_asc": Product.min_price.asc().nulls_last(),
            "price_desc": Product.min_price.desc().nulls_last(),
            "title": Product.title.asc(),
        }
        rows = await self.session.scalars(query.order_by(order[sort], Product.id).limit(limit).offset(offset))
        return rows.all(), total

    async def refresh_aggregates(self, product_ids: Iterable[uuid.UUID]) -> None:
        """Recompute min/max price, stock and offer count from active offers; derive status."""
        ids = list(set(product_ids))
        if not ids:
            return
        await self.session.flush()  # sessions don't autoflush; aggregate must see pending offer changes
        o, v = ProductOffer, ProductVariant
        rows = await self.session.execute(
            select(
                v.product_id,
                func.min(o.price),
                func.max(o.price),
                func.min(o.currency),
                func.bool_or(o.stock_status == StockStatus.IN_STOCK),
                func.count(o.id),
            )
            .join(o, and_(o.variant_id == v.id, o.is_active.is_(True)))
            .where(v.product_id.in_(ids))
            .group_by(v.product_id)
        )
        stats = {r[0]: r[1:] for r in rows}
        products = await self.session.scalars(select(Product).where(Product.id.in_(ids)))
        for p in products:
            min_p, max_p, currency, in_stock, count = stats.get(p.id, (None, None, None, False, 0))
            p.min_price, p.max_price, p.currency = min_p, max_p, currency
            p.in_stock, p.offer_count = bool(in_stock), count
            if p.status not in (ProductStatus.HIDDEN, ProductStatus.MERGED):
                p.status = ProductStatus.ACTIVE if count > 0 else ProductStatus.INACTIVE
        await self.session.flush()

    # Offers ---------------------------------------------------------------
    async def offers_for_raw(self, raw_product_id: uuid.UUID) -> list[ProductOffer]:
        rows = await self.session.scalars(
            select(ProductOffer).where(ProductOffer.raw_product_id == raw_product_id)
        )
        return list(rows)

    async def offers_for_product(
        self, product_id: uuid.UUID, *, active_only: bool
    ) -> Sequence[tuple[ProductOffer, Provider]]:
        q = (
            select(ProductOffer, Provider)
            .join(ProductVariant, ProductVariant.id == ProductOffer.variant_id)
            .join(Provider, Provider.id == ProductOffer.provider_id)
            .where(ProductVariant.product_id == product_id)
        )
        if active_only:
            q = q.where(ProductOffer.is_active.is_(True))
        rows = await self.session.execute(q.order_by(ProductOffer.price.asc().nulls_last()))
        return [(r[0], r[1]) for r in rows]

    async def get_offer(self, offer_id: uuid.UUID) -> ProductOffer | None:
        return await self.session.get(ProductOffer, offer_id)

    async def count_offers_on_variant(self, variant_id: uuid.UUID) -> int:
        return (
            await self.session.scalar(select(func.count()).where(ProductOffer.variant_id == variant_id)) or 0
        )

    async def list_offers(
        self,
        *,
        provider_id: uuid.UUID | None,
        product_id: uuid.UUID | None,
        is_active: bool | None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[tuple[ProductOffer, uuid.UUID]], int]:
        q = select(ProductOffer, ProductVariant.product_id).join(
            ProductVariant, ProductVariant.id == ProductOffer.variant_id
        )
        if provider_id:
            q = q.where(ProductOffer.provider_id == provider_id)
        if product_id:
            q = q.where(ProductVariant.product_id == product_id)
        if is_active is not None:
            q = q.where(ProductOffer.is_active.is_(is_active))
        total = await self.session.scalar(select(func.count()).select_from(q.subquery())) or 0
        rows = await self.session.execute(
            q.order_by(ProductOffer.created_at.desc()).limit(limit).offset(offset)
        )
        return [(r[0], r[1]) for r in rows], total

    async def price_history(self, offer_id: uuid.UUID, limit: int) -> Sequence[PriceHistory]:
        rows = await self.session.scalars(
            select(PriceHistory)
            .where(PriceHistory.offer_id == offer_id)
            .order_by(PriceHistory.recorded_at.desc(), PriceHistory.id.desc())
            .limit(limit)
        )
        return rows.all()

    async def inventory_history(self, offer_id: uuid.UUID, limit: int) -> Sequence[InventoryHistory]:
        rows = await self.session.scalars(
            select(InventoryHistory)
            .where(InventoryHistory.offer_id == offer_id)
            .order_by(InventoryHistory.recorded_at.desc(), InventoryHistory.id.desc())
            .limit(limit)
        )
        return rows.all()

    async def product_image_urls(self, product_id: uuid.UUID) -> list[str]:
        """Distinct provider image URLs across active offers (until Phase 4 product_images)."""
        seen: dict[str, None] = {}
        for offer, _ in await self.offers_for_product(product_id, active_only=True):
            for url in offer.image_urls:
                seen.setdefault(url)
        return list(seen)

    # Matching -------------------------------------------------------------
    async def find_match_candidates(
        self,
        *,
        barcode: str | None,
        sku: str | None,
        title: str,
        exclude_provider_id: uuid.UUID,
        limit: int = 30,
    ) -> Sequence[tuple[ProductVariant, Product, str | None]]:
        conds: list[Any] = [Product.title.op("%")(title)]  # pg_trgm similarity
        if barcode:
            conds.append(ProductVariant.barcode == normalize_code(barcode))
        if sku:
            conds.append(ProductVariant.sku == sku)
        already_offered = (
            exists()
            .where(ProductOffer.variant_id == ProductVariant.id)
            .where(ProductOffer.provider_id == exclude_provider_id)
        )
        rows = await self.session.execute(
            select(ProductVariant, Product, Brand.name)
            .join(Product, Product.id == ProductVariant.product_id)
            .outerjoin(Brand, Brand.id == Product.brand_id)
            .where(Product.status != ProductStatus.MERGED, or_(*conds), ~already_offered)
            .limit(limit)
        )
        return [(r[0], r[1], r[2]) for r in rows]

    async def add_match_candidate(self, candidate: MatchCandidate) -> None:
        await self.session.execute(
            insert(MatchCandidate)
            .values(
                id=candidate.id or uuid.uuid4(),
                offer_id=candidate.offer_id,
                target_variant_id=candidate.target_variant_id,
                confidence=candidate.confidence,
                reasons=candidate.reasons,
                status=MatchStatus.PENDING,
            )
            .on_conflict_do_nothing()
        )

    async def get_match_candidate(self, candidate_id: uuid.UUID) -> MatchCandidate | None:
        return await self.session.get(MatchCandidate, candidate_id, with_for_update=True)

    async def list_match_candidates(
        self, *, status: MatchStatus | None, limit: int, offset: int
    ) -> tuple[Sequence[MatchCandidate], int]:
        q = select(MatchCandidate)
        if status:
            q = q.where(MatchCandidate.status == status)
        total = await self.session.scalar(select(func.count()).select_from(q.subquery())) or 0
        rows = await self.session.scalars(
            q.order_by(MatchCandidate.confidence.desc(), MatchCandidate.created_at)
            .limit(limit)
            .offset(offset)
        )
        return rows.all(), total

    async def reject_other_candidates(
        self, offer_id: uuid.UUID, keep_id: uuid.UUID, user_id: uuid.UUID
    ) -> None:
        await self.session.execute(
            update(MatchCandidate)
            .where(
                MatchCandidate.offer_id == offer_id,
                MatchCandidate.id != keep_id,
                MatchCandidate.status == MatchStatus.PENDING,
            )
            .values(status=MatchStatus.REJECTED, reviewed_by=user_id, reviewed_at=func.now())
        )
