"""Review lifecycle (SRS 10).

    submit -> auto checks -> APPROVED (clean) | PENDING (flagged / moderation required)
    PENDING  -> moderator approve/reject
    APPROVED -> enough open reports -> PENDING ; moderator hide ; upheld report -> HIDDEN
    edit by author -> re-checked like a new submission

Every status change writes a moderation_log row and refreshes the product's rating aggregate
(approved reviews only), which then flows to search ranking.
"""

import asyncio
import hashlib
import uuid
from collections.abc import Sequence
from functools import lru_cache
from typing import Any

from sqlalchemy import case, delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import AppError, ConflictError, NotFoundError, PermissionDeniedError
from app.modules.catalog.models import Product, ProductStatus
from app.modules.images.processing import InvalidImageError, inspect, render_variant
from app.modules.images.settings import ImageSettings, env_defaults
from app.modules.images.storage.base import ImageStorage
from app.modules.images.storage.local_fs import LocalFSStorage
from app.modules.reviews.models import (
    ModerationLog,
    RatingAggregate,
    ReportStatus,
    Review,
    ReviewImage,
    ReviewReport,
    ReviewSource,
    ReviewStatus,
    ReviewVote,
)
from app.modules.reviews.schemas import (
    Attribution,
    ImportedReviewIn,
    RatingSummary,
    ReportIn,
    ReviewImageOut,
    ReviewIn,
    ReviewOut,
    ReviewSort,
    ReviewUpdate,
)
from app.modules.reviews.scoring import auto_check, bayesian_average, display_name
from app.modules.users.models import User

REVIEWABLE = (ProductStatus.ACTIVE, ProductStatus.INACTIVE)
REVIEW_IMAGE_BOX = 1600


@lru_cache
def get_review_storage() -> ImageStorage:
    return LocalFSStorage(get_settings().review_images_dir)


async def verify_purchase(session: AsyncSession, user_id: uuid.UUID, product_id: uuid.UUID) -> bool:
    """True when this user has a delivered order containing the product (guest orders can't be
    linked to a reviewer, so only logged-in purchases count)."""
    from app.modules.orders.models import Order, OrderItem, VendorOrder
    from app.modules.providers.order_contract import VendorOrderState

    found = await session.scalar(
        select(OrderItem.id)
        .join(VendorOrder, VendorOrder.id == OrderItem.vendor_order_id)
        .join(Order, Order.id == VendorOrder.order_id)
        .where(
            Order.user_id == user_id,
            OrderItem.product_id == product_id,
            VendorOrder.state == VendorOrderState.DELIVERED,
        )
        .limit(1)
    )
    return found is not None


def review_image_url(image_id: uuid.UUID) -> str:
    s = get_settings()
    return s.api_url(f"{s.api_v1_prefix}/reviews/images/{image_id}")


class ReviewService:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session
        self.cfg = get_settings()
        # Products whose rating changed in this unit of work (reindex them after commit).
        self.touched_products: set[uuid.UUID] = set()

    # Helpers ---------------------------------------------------------------
    async def product(self, product_id: uuid.UUID) -> Product:
        p = await self.s.get(Product, product_id)
        if p and p.status == ProductStatus.MERGED and p.merged_into_id:
            p = await self.s.get(Product, p.merged_into_id)
        if not p or p.status not in REVIEWABLE:
            raise NotFoundError("Product not found")
        return p

    async def get(self, review_id: uuid.UUID, *, for_update: bool = False) -> Review:
        r = await self.s.get(Review, review_id, with_for_update=for_update)
        if not r:
            raise NotFoundError("Review not found")
        return r

    def _log(
        self, r: Review, action: str, actor: uuid.UUID | None, old: ReviewStatus | None, reason: str | None
    ) -> None:
        self.s.add(
            ModerationLog(
                review_id=r.id,
                actor_id=actor,
                action=action,
                from_status=old.value if old else None,
                to_status=r.status.value,
                reason=reason,
            )
        )

    def _initial_status(self, title: str | None, body: str) -> tuple[ReviewStatus, str | None]:
        check = auto_check(title, body, self.cfg.reviews_blocked_words)
        if not check.clean:
            return ReviewStatus.PENDING, "; ".join(check.flags)
        if self.cfg.reviews_require_moderation:
            return ReviewStatus.PENDING, "awaiting moderation"
        return ReviewStatus.APPROVED, None

    async def _set_status(
        self, r: Review, status: ReviewStatus, action: str, actor: uuid.UUID | None, reason: str | None
    ) -> None:
        old = r.status
        r.status = status
        r.moderation_reason = reason
        self._log(r, action, actor, old, reason)
        await self.s.flush()
        if ReviewStatus.APPROVED in (old, status):
            await self.refresh_aggregate(r.product_id)

    # Customer actions --------------------------------------------------------
    async def mine(self, product_id: uuid.UUID, user: User) -> Review | None:
        """The shopper's own review of a product, in any status (None if they haven't written one)."""
        product = await self.product(product_id)
        return await self.s.scalar(
            select(Review).where(Review.product_id == product.id, Review.user_id == user.id)
        )

    async def create(self, product_id: uuid.UUID, user: User, data: ReviewIn) -> Review:
        product = await self.product(product_id)
        status, reason = self._initial_status(data.title, data.body)
        review = Review(
            id=uuid.uuid4(),
            product_id=product.id,
            user_id=user.id,
            rating=data.rating,
            title=data.title,
            body=data.body.strip(),
            status=status,
            moderation_reason=reason,
            verified_purchase=await verify_purchase(self.s, user.id, product.id),
            source=ReviewSource.MARKETPLACE,
        )
        try:
            async with self.s.begin_nested():
                self.s.add(review)
                await self.s.flush()
        except IntegrityError:
            raise ConflictError("You have already reviewed this product; edit your review instead") from None
        self._log(
            review,
            "auto_flagged" if reason and status == ReviewStatus.PENDING else "submitted",
            None,
            None,
            reason,
        )
        if status == ReviewStatus.APPROVED:
            await self.refresh_aggregate(product.id)
        return review

    async def update(self, review_id: uuid.UUID, user: User, data: ReviewUpdate) -> Review:
        r = await self._own(review_id, user)
        if r.status == ReviewStatus.HIDDEN:
            raise PermissionDeniedError("This review was removed by moderation and can't be edited")
        changes = data.model_dump(exclude_unset=True)
        if not changes:
            return r
        for k, v in changes.items():
            setattr(r, k, v.strip() if isinstance(v, str) and k == "body" else v)
        r.edited_at = func.now()
        status, reason = self._initial_status(r.title, r.body)
        await self._set_status(r, status, "edited", user.id, reason)
        if status == ReviewStatus.APPROVED:
            await self.refresh_aggregate(r.product_id)  # rating may have changed
        await self.s.refresh(r)
        return r

    async def delete(self, review_id: uuid.UUID, user: User) -> None:
        r = await self._own(review_id, user)
        was_approved, product_id = r.status == ReviewStatus.APPROVED, r.product_id
        keys = list(
            await self.s.scalars(select(ReviewImage.storage_key).where(ReviewImage.review_id == r.id))
        )
        await self.s.delete(r)
        await self.s.flush()
        for key in keys:
            if not await self.s.scalar(select(func.count()).where(ReviewImage.storage_key == key)):
                await get_review_storage().delete(key)
        if was_approved:
            await self.refresh_aggregate(product_id)

    async def _own(self, review_id: uuid.UUID, user: User) -> Review:
        r = await self.get(review_id, for_update=True)
        if r.user_id != user.id:
            raise PermissionDeniedError("Not your review")
        return r

    async def vote(self, review_id: uuid.UUID, user: User, helpful: bool | None) -> Review:
        """helpful=None removes the vote. Counts are recomputed, never incremented blindly."""
        r = await self.get(review_id, for_update=True)
        if r.status != ReviewStatus.APPROVED:
            raise NotFoundError("Review not found")
        if r.user_id == user.id:
            raise PermissionDeniedError("You can't vote on your own review")
        if helpful is None:
            await self.s.execute(
                delete(ReviewVote).where(ReviewVote.review_id == r.id, ReviewVote.user_id == user.id)
            )
        else:
            stmt = insert(ReviewVote).values(review_id=r.id, user_id=user.id, is_helpful=helpful)
            await self.s.execute(
                stmt.on_conflict_do_update(
                    index_elements=["review_id", "user_id"], set_={"is_helpful": helpful}
                )
            )
        row = (
            await self.s.execute(
                select(
                    func.count().filter(ReviewVote.is_helpful.is_(True)),
                    func.count().filter(ReviewVote.is_helpful.is_(False)),
                ).where(ReviewVote.review_id == r.id)
            )
        ).one()
        r.helpful_count, r.unhelpful_count = int(row[0]), int(row[1])
        await self.s.flush()
        return r

    async def report(self, review_id: uuid.UUID, user: User, data: ReportIn) -> ReviewReport:
        r = await self.get(review_id, for_update=True)
        if r.status not in (ReviewStatus.APPROVED, ReviewStatus.PENDING):
            raise NotFoundError("Review not found")
        if r.user_id == user.id:
            raise PermissionDeniedError("You can't report your own review")
        report = ReviewReport(
            id=uuid.uuid4(), review_id=r.id, user_id=user.id, reason=data.reason, comment=data.comment
        )
        try:
            async with self.s.begin_nested():
                self.s.add(report)
                await self.s.flush()
        except IntegrityError:
            raise ConflictError("You have already reported this review") from None
        await self._sync_report_count(r)
        if r.status == ReviewStatus.APPROVED and r.open_report_count >= self.cfg.reviews_report_threshold:
            await self._set_status(
                r, ReviewStatus.PENDING, "requeued_by_reports", None, f"{r.open_report_count} open reports"
            )
        return report

    async def _sync_report_count(self, r: Review) -> None:
        r.open_report_count = int(
            await self.s.scalar(
                select(func.count()).where(
                    ReviewReport.review_id == r.id, ReviewReport.status == ReportStatus.OPEN
                )
            )
            or 0
        )
        await self.s.flush()

    async def add_image(self, review_id: uuid.UUID, user: User, data: bytes) -> ReviewImage:
        r = await self._own(review_id, user)
        count = await self.s.scalar(select(func.count()).where(ReviewImage.review_id == r.id)) or 0
        if count >= self.cfg.reviews_max_images:
            raise AppError(f"A review can have at most {self.cfg.reviews_max_images} images")
        settings = ImageSettings.model_validate(
            {**env_defaults(), "max_input_mb": self.cfg.reviews_image_max_mb}
        )
        try:
            info, img = await asyncio.to_thread(inspect, data, settings)
        except InvalidImageError as exc:
            raise AppError(f"Invalid image: {exc}") from None
        # Re-encode: drops metadata (GPS/EXIF) and any payload hidden in the original file.
        out = await asyncio.to_thread(render_variant, img, "review", REVIEW_IMAGE_BOX, 85, info.has_alpha)
        key = hashlib.sha256(out.data).hexdigest()
        await get_review_storage().put(key, out.data)
        image = ReviewImage(
            id=uuid.uuid4(),
            review_id=r.id,
            storage_key=key,
            width=out.width,
            height=out.height,
            size_bytes=len(out.data),
            sort_order=count,
        )
        self.s.add(image)
        await self.s.flush()
        return image

    # Moderation ----------------------------------------------------------------
    async def remove_image(self, review_id: uuid.UUID, image_id: uuid.UUID, user: User) -> None:
        r = await self._own(review_id, user)
        image = await self.s.get(ReviewImage, image_id)
        if not image or image.review_id != r.id:
            raise NotFoundError("Image not found")
        key = image.storage_key
        await self.s.delete(image)
        await self.s.flush()
        # Files are content-addressed, so another image may share this one.
        if not await self.s.scalar(select(func.count()).where(ReviewImage.storage_key == key)):
            await get_review_storage().delete(key)

    async def moderate(self, review_id: uuid.UUID, admin: User, action: str, reason: str | None) -> Review:
        r = await self.get(review_id, for_update=True)
        target = {
            "approve": ReviewStatus.APPROVED,
            "reject": ReviewStatus.REJECTED,
            "hide": ReviewStatus.HIDDEN,
        }[action]
        if r.status == target:
            raise ConflictError(f"Review is already {target.value}")
        await self._set_status(r, target, action, admin.id, reason)
        return r

    async def resolve_report(
        self, report_id: uuid.UUID, admin: User, action: str, reason: str | None
    ) -> ReviewReport:
        report = await self.s.get(ReviewReport, report_id, with_for_update=True)
        if not report:
            raise NotFoundError("Report not found")
        if report.status != ReportStatus.OPEN:
            raise ConflictError(f"Report already {report.status.value}")
        r = await self.get(report.review_id, for_update=True)
        if action == "uphold":
            # Upholding one report resolves all open reports on the review.
            for rep in await self.s.scalars(
                select(ReviewReport).where(
                    ReviewReport.review_id == r.id, ReviewReport.status == ReportStatus.OPEN
                )
            ):
                rep.status, rep.resolved_by, rep.resolved_at = ReportStatus.UPHELD, admin.id, func.now()
            if r.status != ReviewStatus.HIDDEN:
                await self._set_status(
                    r, ReviewStatus.HIDDEN, "report_upheld", admin.id, reason or report.reason.value
                )
        else:
            report.status, report.resolved_by, report.resolved_at = (
                ReportStatus.DISMISSED,
                admin.id,
                func.now(),
            )
        await self._sync_report_count(r)
        await self.s.refresh(report)
        return report

    async def import_reviews(
        self,
        admin: User,
        product_id: uuid.UUID,
        source_name: str,
        source_url: str | None,
        authorization: str,
        items: Sequence[ImportedReviewIn],
    ) -> dict[str, int]:
        product = await self.product(product_id)
        created = skipped = 0
        for item in items:
            exists = await self.s.scalar(
                select(Review.id).where(
                    Review.source == ReviewSource.IMPORTED,
                    Review.source_name == source_name,
                    Review.external_review_id == item.external_review_id,
                )
            )
            if exists:
                skipped += 1
                continue
            status, reason = self._initial_status(item.title, item.body)
            r = Review(
                id=uuid.uuid4(),
                product_id=product.id,
                user_id=None,
                rating=item.rating,
                title=item.title,
                body=item.body,
                status=status,
                moderation_reason=reason,
                verified_purchase=False,
                source=ReviewSource.IMPORTED,
                author_display_name=item.author_display_name,
                source_name=source_name,
                source_url=source_url,
                source_authorization=authorization,
                external_review_id=item.external_review_id,
            )
            if item.created_at:
                r.created_at = item.created_at
            self.s.add(r)
            await self.s.flush()
            self._log(r, "imported", admin.id, None, f"authorized: {authorization}")
            created += 1
        await self.refresh_aggregate(product.id)
        return {"created": created, "skipped_duplicates": skipped}

    # Reading -----------------------------------------------------------------
    async def list_public(
        self,
        product_id: uuid.UUID,
        *,
        sort: ReviewSort,
        rating: int | None,
        with_images: bool,
        limit: int,
        offset: int,
    ) -> tuple[list[ReviewOut], int]:
        q = select(Review).where(Review.product_id == product_id, Review.status == ReviewStatus.APPROVED)
        if rating:
            q = q.where(Review.rating == rating)
        if with_images:
            q = q.where(select(ReviewImage.id).where(ReviewImage.review_id == Review.id).exists())
        total = await self.s.scalar(select(func.count()).select_from(q.subquery())) or 0
        orders: dict[str, list[Any]] = {
            "newest": [Review.created_at.desc()],
            "helpful": [(Review.helpful_count - Review.unhelpful_count).desc(), Review.created_at.desc()],
            "rating_high": [Review.rating.desc(), Review.created_at.desc()],
            "rating_low": [Review.rating.asc(), Review.created_at.desc()],
        }
        rows = list(await self.s.scalars(q.order_by(*orders[sort], Review.id).limit(limit).offset(offset)))
        return await self.to_out(rows), total

    async def to_out(self, reviews: Sequence[Review], cls: type[ReviewOut] = ReviewOut) -> list[ReviewOut]:
        if not reviews:
            return []
        ids = [r.id for r in reviews]
        user_ids = {r.user_id for r in reviews if r.user_id}
        names = (
            {u.id: u.full_name for u in await self.s.scalars(select(User).where(User.id.in_(user_ids)))}
            if user_ids
            else {}
        )
        images: dict[uuid.UUID, list[ReviewImageOut]] = {i: [] for i in ids}
        for img in await self.s.scalars(
            select(ReviewImage).where(ReviewImage.review_id.in_(ids)).order_by(ReviewImage.sort_order)
        ):
            images[img.review_id].append(
                ReviewImageOut(id=img.id, url=review_image_url(img.id), width=img.width, height=img.height)
            )
        out = []
        for r in reviews:
            imported = r.source == ReviewSource.IMPORTED
            data = {
                "id": r.id,
                "product_id": r.product_id,
                "rating": r.rating,
                "title": r.title,
                "body": r.body,
                "author": r.author_display_name if imported else display_name(names.get(r.user_id)),  # type: ignore[arg-type]
                "verified_purchase": r.verified_purchase,
                "helpful_count": r.helpful_count,
                "unhelpful_count": r.unhelpful_count,
                "images": images[r.id],
                "attribution": Attribution(source_name=r.source_name or "", source_url=r.source_url)
                if imported
                else None,
                "created_at": r.created_at,
                "edited_at": r.edited_at,
                "status": r.status,
                "moderation_reason": r.moderation_reason,
                "user_id": r.user_id,
                "source": r.source,
                "open_report_count": r.open_report_count,
                "source_authorization": r.source_authorization,
            }
            out.append(cls.model_validate({k: v for k, v in data.items() if k in cls.model_fields}))
        return out

    async def summary(self, product_id: uuid.UUID) -> RatingSummary:
        agg = await self.s.get(RatingAggregate, product_id)
        if agg is None:
            return RatingSummary(
                product_id=product_id,
                review_count=0,
                rating_avg=0,
                rating_adjusted=0,
                distribution={i: 0 for i in range(5, 0, -1)},
                verified_count=0,
            )
        return RatingSummary(
            product_id=product_id,
            review_count=agg.review_count,
            rating_avg=agg.rating_avg,
            rating_adjusted=agg.rating_adjusted,
            distribution={5: agg.count_5, 4: agg.count_4, 3: agg.count_3, 2: agg.count_2, 1: agg.count_1},
            verified_count=agg.verified_count,
        )

    # Aggregates ----------------------------------------------------------------
    async def refresh_aggregate(self, product_id: uuid.UUID) -> RatingAggregate:
        await self.s.flush()
        approved = (Review.product_id == product_id) & (Review.status == ReviewStatus.APPROVED)
        star = [func.count(case((Review.rating == i, 1))) for i in range(1, 6)]
        row = (
            await self.s.execute(
                select(
                    func.count(Review.id),
                    func.coalesce(func.sum(Review.rating), 0),
                    func.count(case((Review.verified_purchase.is_(True), 1))),
                    *star,
                ).where(approved)
            )
        ).one()
        count, total, verified = int(row[0]), int(row[1]), int(row[2])
        global_mean = float(
            await self.s.scalar(select(func.avg(Review.rating)).where(Review.status == ReviewStatus.APPROVED))
            or 0
        )
        values = {
            "review_count": count,
            "rating_sum": total,
            "rating_avg": round(total / count, 4) if count else 0.0,
            "rating_adjusted": bayesian_average(
                total, count, global_mean, self.cfg.reviews_bayes_prior_weight
            ),
            "verified_count": verified,
            **{f"count_{i}": int(row[2 + i]) for i in range(1, 6)},
        }
        stmt = insert(RatingAggregate).values(product_id=product_id, **values)
        await self.s.execute(
            stmt.on_conflict_do_update(
                index_elements=["product_id"], set_={**values, "updated_at": func.now()}
            )
        )
        agg = await self.s.get(RatingAggregate, product_id, populate_existing=True)
        assert agg is not None
        self.touched_products.add(product_id)
        return agg
