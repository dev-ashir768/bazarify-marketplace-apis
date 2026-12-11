import uuid
from collections.abc import Sequence
from decimal import Decimal

from sqlalchemy import String, delete, func, select

from app.core.exceptions import AppError, ConflictError, NotFoundError
from app.modules.catalog.models import (
    LOCKABLE_FIELDS,
    Brand,
    Category,
    MatchCandidate,
    MatchStatus,
    Product,
    ProductOffer,
    ProductStatus,
    ProductVariant,
)
from app.modules.catalog.repository import CatalogRepository, ProductSort
from app.modules.catalog.schemas import (
    AdminProductDetail,
    AdminProductItem,
    BrandOut,
    CategoryOut,
    MatchCandidateDetail,
    MatchCandidateOut,
    OfferOut,
    Page,
    ProductAdminUpdate,
    ProductDetail,
    ProductListItem,
    ProviderRef,
    StoreRef,
    VariantOut,
)
from app.modules.images.schemas import ImageOut
from app.modules.images.service import product_galleries
from app.modules.images.settings import ImageSettings, load_image_settings
from app.modules.reviews.models import RatingAggregate
from app.modules.stores.models import Store

PUBLIC_STATUSES = (ProductStatus.ACTIVE,)
LISTING_VARIANT = "medium"


class CatalogService:
    def __init__(self, repo: CatalogRepository) -> None:
        self.repo = repo
        self._image_settings: ImageSettings | None = None

    async def _images(self, p: Product) -> list[ImageOut]:
        if self._image_settings is None:
            self._image_settings = await load_image_settings(self.repo.session)
        gallery = (await product_galleries(self.repo.session, [p.id]))[p.id]
        return [ImageOut.build(img, self._image_settings.profiles, fallback_alt=p.title) for img in gallery]

    # Shaping ---------------------------------------------------------------
    async def _list_items[T: ProductListItem](self, products: Sequence[Product], cls: type[T]) -> list[T]:
        """Shape many products with a fixed number of queries (no per-product lookups)."""
        if not products:
            return []
        s = self.repo.session
        ids = [p.id for p in products]
        brand_ids = {p.brand_id for p in products if p.brand_id}
        cat_ids = {p.category_id for p in products if p.category_id}
        brands = (
            {b.id: b for b in await s.scalars(select(Brand).where(Brand.id.in_(brand_ids)))}
            if brand_ids
            else {}
        )
        cats = (
            {c.id: c for c in await s.scalars(select(Category).where(Category.id.in_(cat_ids)))}
            if cat_ids
            else {}
        )
        ratings = {
            r.product_id: r
            for r in await s.scalars(select(RatingAggregate).where(RatingAggregate.product_id.in_(ids)))
        }
        if self._image_settings is None:
            self._image_settings = await load_image_settings(s)
        profiles = self._image_settings.profiles
        galleries = await product_galleries(s, ids)
        # Provider URL fallback only for products whose images aren't processed yet.
        need_fallback = [p.id for p in products if not galleries.get(p.id)]
        fallback: dict[uuid.UUID, str] = {}
        if need_fallback:
            rows = await s.execute(
                select(ProductVariant.product_id, ProductOffer.image_urls)
                .join(ProductOffer, ProductOffer.variant_id == ProductVariant.id)
                .where(ProductVariant.product_id.in_(need_fallback), ProductOffer.is_active.is_(True))
                .order_by(ProductOffer.created_at)
            )
            for pid, urls in rows:
                if urls and pid not in fallback:
                    fallback[pid] = urls[0]

        out: list[T] = []
        for p in products:
            gallery = galleries.get(p.id) or []
            primary = ImageOut.build(gallery[0], profiles, fallback_alt=p.title) if gallery else None
            image_url = (
                (primary.urls.get(LISTING_VARIANT) or next(iter(primary.urls.values())))
                if primary
                else fallback.get(p.id)
            )
            rating = ratings.get(p.id)
            brand = brands.get(p.brand_id) if p.brand_id else None
            cat = cats.get(p.category_id) if p.category_id else None
            out.append(
                cls.model_validate(p).model_copy(
                    update={
                        "brand": BrandOut.model_validate(brand) if brand else None,
                        "category": CategoryOut.model_validate(cat) if cat else None,
                        "image_url": image_url,
                        "image": primary,
                        "rating_avg": rating.rating_avg if rating else 0,
                        "review_count": rating.review_count if rating else 0,
                    }
                )
            )
        return out

    async def _list_item[T: ProductListItem](self, p: Product, cls: type[T]) -> T:
        return (await self._list_items([p], cls))[0]

    async def _offers(self, product_id: uuid.UUID, *, active_only: bool) -> list[OfferOut]:
        rows = await self.repo.offers_for_product(product_id, active_only=active_only)
        store_ids = {o.store_id for o, _ in rows if o.store_id}
        stores = (
            {s.id: s for s in await self.repo.session.scalars(select(Store).where(Store.id.in_(store_ids)))}
            if store_ids
            else {}
        )
        return [
            OfferOut.from_orm_with(
                o,
                provider=ProviderRef.model_validate(prov),
                store=StoreRef.model_validate(stores[o.store_id]) if o.store_id in stores else None,
            )
            for o, prov in rows
        ]

    # Public ------------------------------------------------------------------
    async def list_public(
        self,
        *,
        q: str | None,
        category: str | None,
        brand: str | None,
        min_price: Decimal | None,
        max_price: Decimal | None,
        in_stock: bool | None,
        sort: ProductSort,
        limit: int,
        offset: int,
    ) -> Page[ProductListItem]:
        rows, total = await self.repo.list_products(
            statuses=PUBLIC_STATUSES,
            q=q,
            category_path=category,
            brand_slug=brand,
            min_price=min_price,
            max_price=max_price,
            in_stock=in_stock,
            sort=sort,
            limit=limit,
            offset=offset,
        )
        items = await self._list_items(rows, ProductListItem)
        return Page(items=items, total=total, limit=limit, offset=offset)

    async def _resolve_public(self, id_or_slug: str) -> Product:
        try:
            product = await self.repo.get_product(uuid.UUID(id_or_slug))
        except ValueError:
            product = await self.repo.get_product_by_slug(id_or_slug)
        # Follow merges so old links keep working.
        if product and product.status == ProductStatus.MERGED and product.merged_into_id:
            product = await self.repo.get_product(product.merged_into_id)
        if not product or product.status not in (ProductStatus.ACTIVE, ProductStatus.INACTIVE):
            raise NotFoundError("Product not found")
        return product

    async def get_public(self, id_or_slug: str) -> ProductDetail:
        p = await self._resolve_public(id_or_slug)
        detail = await self._list_item(p, ProductDetail)
        return detail.model_copy(
            update={
                "variants": [VariantOut.model_validate(v) for v in p.variants],
                "images": await self._images(p),
                "offers": await self._offers(p.id, active_only=True),
            }
        )

    async def public_offers(self, id_or_slug: str) -> list[OfferOut]:
        p = await self._resolve_public(id_or_slug)
        return await self._offers(p.id, active_only=True)

    # Admin -------------------------------------------------------------------
    async def get_admin(self, product_id: uuid.UUID) -> AdminProductDetail:
        p = await self.repo.get_product(product_id)
        if not p:
            raise NotFoundError("Product not found")
        detail = await self._list_item(p, AdminProductDetail)
        return detail.model_copy(
            update={
                "variants": [VariantOut.model_validate(v) for v in p.variants],
                "images": await self._images(p),
                "offers": await self._offers(p.id, active_only=False),
            }
        )

    async def list_admin(
        self,
        *,
        status: ProductStatus | None,
        q: str | None,
        provider_id: uuid.UUID | None,
        limit: int,
        offset: int,
        store_id: uuid.UUID | None = None,
        category_id: uuid.UUID | None = None,
        uncategorized: bool = False,
    ) -> Page[AdminProductItem]:
        rows, total = await self.repo.list_products(
            statuses=[status] if status else list(ProductStatus),
            q=q,
            provider_id=provider_id,
            store_id=store_id,
            category_id=category_id,
            uncategorized=uncategorized,
            limit=limit,
            offset=offset,
        )
        items = await self._list_items(rows, AdminProductItem)
        return Page(items=items, total=total, limit=limit, offset=offset)

    async def update_admin(self, product_id: uuid.UUID, data: ProductAdminUpdate) -> AdminProductItem:
        p = await self.repo.get_product(product_id)
        if not p or p.status == ProductStatus.MERGED:
            raise NotFoundError("Product not found")
        unknown = set(data.unlock_fields) - LOCKABLE_FIELDS
        if unknown:
            raise AppError(f"Unknown fields: {sorted(unknown)}")
        if data.brand_id and not await self.repo.get_brand(data.brand_id):
            raise AppError("Brand not found")
        if data.category_id and not await self.repo.get_category(data.category_id):
            raise AppError("Category not found")

        locked = set(p.locked_fields or [])
        for key, value in data.model_dump(exclude_unset=True, exclude={"hidden", "unlock_fields"}).items():
            setattr(p, key, value)
            locked.add(key)
        locked -= set(data.unlock_fields)
        p.locked_fields = sorted(locked)

        if data.hidden is True:
            p.status = ProductStatus.HIDDEN
        elif data.hidden is False and p.status == ProductStatus.HIDDEN:
            p.status = ProductStatus.INACTIVE  # refresh_aggregates re-derives active/inactive
        await self.repo.refresh_aggregates([p.id])
        await self.repo.session.refresh(p)
        return await self._list_item(p, AdminProductItem)

    async def bulk_set_category(
        self, product_ids: Sequence[uuid.UUID], category_id: uuid.UUID | None
    ) -> list[uuid.UUID]:
        """category_id set: put the products in it and lock it (sync and store defaults won't
        change it). None: unlock, back to automatic (their store's default category)."""
        if category_id and not await self.repo.get_category(category_id):
            raise AppError("Category not found")
        s = self.repo.session
        products = list(
            await s.scalars(
                select(Product).where(Product.id.in_(product_ids), Product.status != ProductStatus.MERGED)
            )
        )
        defaults: dict[uuid.UUID, uuid.UUID] = {}
        if category_id is None:
            rows = await s.execute(
                select(ProductVariant.product_id, func.min(Store.default_category_id.cast(String)))
                .join(ProductOffer, ProductOffer.variant_id == ProductVariant.id)
                .join(Store, Store.id == ProductOffer.store_id)
                .where(ProductVariant.product_id.in_([p.id for p in products]))
                .where(Store.default_category_id.is_not(None))
                .group_by(ProductVariant.product_id)
            )
            defaults = {pid: uuid.UUID(cid) for pid, cid in rows}
        for p in products:
            locked = set(p.locked_fields or [])
            if category_id is None:
                locked.discard("category_id")
                if p.id in defaults:
                    p.category_id = defaults[p.id]
            else:
                p.category_id = category_id
                locked.add("category_id")
            p.locked_fields = sorted(locked)
        await s.flush()
        return [p.id for p in products]

    async def candidate_detail(self, c: MatchCandidate) -> MatchCandidateDetail:
        offer = await self.repo.get_offer(c.offer_id)
        target_variant = await self.repo.get_variant(c.target_variant_id)
        assert offer and target_variant
        source_variant = await self.repo.get_variant(offer.variant_id)
        assert source_variant
        src = await self.repo.get_product(source_variant.product_id)
        tgt = await self.repo.get_product(target_variant.product_id)
        assert src and tgt
        return MatchCandidateDetail(
            **MatchCandidateOut.model_validate(c).model_dump(),
            source_product=await self._list_item(src, ProductListItem),
            target_product=await self._list_item(tgt, ProductListItem),
        )

    async def review_candidates(
        self, status: MatchStatus | None, limit: int, offset: int
    ) -> Page[MatchCandidateDetail]:
        rows, total = await self.repo.list_match_candidates(status=status, limit=limit, offset=offset)
        items = [await self.candidate_detail(c) for c in rows]
        return Page(items=items, total=total, limit=limit, offset=offset)

    async def reject_candidate(self, candidate_id: uuid.UUID, user_id: uuid.UUID) -> MatchCandidateDetail:
        c = await self._pending(candidate_id)
        c.status, c.reviewed_by, c.reviewed_at = MatchStatus.REJECTED, user_id, func.now()
        await self.repo.session.flush()
        await self.repo.session.refresh(c)
        return await self.candidate_detail(c)

    async def approve_candidate(self, candidate_id: uuid.UUID, user_id: uuid.UUID) -> MatchCandidateDetail:
        """Moves the offer onto the target variant; removes the now-empty source variant/product."""
        c = await self._pending(candidate_id)
        offer = await self.repo.get_offer(c.offer_id)
        target = await self.repo.get_variant(c.target_variant_id)
        if not offer or not target:
            raise NotFoundError("Offer or target variant no longer exists")
        source_variant = await self.repo.get_variant(offer.variant_id)
        assert source_variant is not None
        source_product_id = source_variant.product_id
        target_product = await self.repo.get_product(target.product_id)
        if not target_product or target_product.status == ProductStatus.MERGED:
            raise ConflictError("Target product was merged elsewhere")

        offer.variant_id = target.id
        await self.repo.session.flush()
        if await self.repo.count_offers_on_variant(source_variant.id) == 0:
            await self.repo.session.execute(
                delete(ProductVariant).where(ProductVariant.id == source_variant.id)
            )
        source_product = await self.repo.get_product(source_product_id)
        assert source_product is not None
        await self.repo.session.refresh(source_product, ["variants"])
        if not source_product.variants:
            source_product.status = ProductStatus.MERGED
            source_product.merged_into_id = target_product.id

        c.status, c.reviewed_by, c.reviewed_at = MatchStatus.APPROVED, user_id, func.now()
        await self.repo.reject_other_candidates(offer.id, c.id, user_id)
        await self.repo.refresh_aggregates([source_product_id, target_product.id])
        await self.repo.session.refresh(c)
        return await self.candidate_detail(c)

    async def _pending(self, candidate_id: uuid.UUID) -> MatchCandidate:
        c = await self.repo.get_match_candidate(candidate_id)
        if not c:
            raise NotFoundError("Match candidate not found")
        if c.status != MatchStatus.PENDING:
            raise ConflictError(f"Candidate already {c.status.value}")
        return c

    async def brands(self) -> Sequence[BrandOut]:
        return [BrandOut.model_validate(b) for b in await self.repo.list_brands()]

    async def categories(self) -> Sequence[CategoryOut]:
        return [CategoryOut.model_validate(c) for c in await self.repo.list_categories()]
