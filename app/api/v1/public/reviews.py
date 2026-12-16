import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, File, Query, Response, UploadFile, status
from fastapi.responses import FileResponse

from app.core.config import get_settings
from app.core.deps import CurrentUser, SessionDep
from app.core.exceptions import AppError, NotFoundError
from app.core.rate_limit import user_rate_limit
from app.core.website_cache import CATALOG, PRODUCT, REVIEWS, notify_website_revalidate
from app.modules.reviews.models import Review, ReviewImage, ReviewStatus
from app.modules.reviews.schemas import (
    MyReviewOut,
    RatingSummary,
    ReportIn,
    ReviewImageOut,
    ReviewIn,
    ReviewOut,
    ReviewPage,
    ReviewSort,
    ReviewUpdate,
    VoteIn,
)
from app.modules.reviews.service import ReviewService, get_review_storage, review_image_url
from app.modules.tracking.models import EventType
from app.modules.tracking.service import TrackingService
from app.workers.dispatch import enqueue_search_index

router = APIRouter(tags=["reviews"])


async def _commit_and_reindex(session: SessionDep, svc: ReviewService) -> None:
    await session.commit()
    if svc.touched_products:
        enqueue_search_index(svc.touched_products)  # rating feeds search ranking
    # The storefront caches reviews and ratings: refresh them as soon as a review changes.
    notify_website_revalidate([REVIEWS, CATALOG, PRODUCT])


async def _mine(svc: ReviewService, review: Review) -> MyReviewOut:
    out = (await svc.to_out([review], MyReviewOut))[0]
    assert isinstance(out, MyReviewOut)
    return out


@router.get("/products/{product_id}/reviews", response_model=ReviewPage)
async def list_reviews(
    product_id: uuid.UUID,
    session: SessionDep,
    sort: ReviewSort = "helpful",
    rating: Annotated[int | None, Query(ge=1, le=5)] = None,
    with_images: bool = False,
    limit: Annotated[int, Query(ge=1, le=50)] = 10,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ReviewPage:
    svc = ReviewService(session)
    product = await svc.product(product_id)
    items, total = await svc.list_public(
        product.id, sort=sort, rating=rating, with_images=with_images, limit=limit, offset=offset
    )
    return ReviewPage(
        summary=await svc.summary(product.id), items=items, total=total, limit=limit, offset=offset
    )


@router.get("/products/{product_id}/rating", response_model=RatingSummary)
async def rating_summary(product_id: uuid.UUID, session: SessionDep) -> RatingSummary:
    svc = ReviewService(session)
    return await svc.summary((await svc.product(product_id)).id)


@router.get("/products/{product_id}/reviews/mine", response_model=MyReviewOut | None)
async def my_review(product_id: uuid.UUID, user: CurrentUser, session: SessionDep) -> MyReviewOut | None:
    """The signed-in shopper's own review of this product (any status), or null."""
    svc = ReviewService(session)
    review = await svc.mine(product_id, user)
    return await _mine(svc, review) if review else None


@router.post(
    "/products/{product_id}/reviews",
    response_model=MyReviewOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(user_rate_limit("reviews:create", limit=10, window_s=3600))],
)
async def create_review(
    product_id: uuid.UUID, data: ReviewIn, user: CurrentUser, session: SessionDep
) -> MyReviewOut:
    svc = ReviewService(session)
    review = await svc.create(product_id, user, data)
    await TrackingService(session).record(EventType.REVIEW_SUBMIT, review.product_id, user.id)
    out = await _mine(svc, review)
    await _commit_and_reindex(session, svc)
    return out


@router.patch("/reviews/{review_id}", response_model=MyReviewOut)
async def update_review(
    review_id: uuid.UUID, data: ReviewUpdate, user: CurrentUser, session: SessionDep
) -> MyReviewOut:
    svc = ReviewService(session)
    review = await svc.update(review_id, user, data)
    out = await _mine(svc, review)
    await _commit_and_reindex(session, svc)
    return out


@router.delete("/reviews/{review_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_review(review_id: uuid.UUID, user: CurrentUser, session: SessionDep) -> Response:
    svc = ReviewService(session)
    await svc.delete(review_id, user)
    await _commit_and_reindex(session, svc)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put(
    "/reviews/{review_id}/vote",
    response_model=ReviewOut,
    dependencies=[Depends(user_rate_limit("reviews:vote", limit=120, window_s=3600))],
)
async def vote(review_id: uuid.UUID, data: VoteIn, user: CurrentUser, session: SessionDep) -> ReviewOut:
    svc = ReviewService(session)
    return (await svc.to_out([await svc.vote(review_id, user, data.helpful)]))[0]


@router.delete("/reviews/{review_id}/vote", response_model=ReviewOut)
async def remove_vote(review_id: uuid.UUID, user: CurrentUser, session: SessionDep) -> ReviewOut:
    svc = ReviewService(session)
    return (await svc.to_out([await svc.vote(review_id, user, None)]))[0]


@router.post(
    "/reviews/{review_id}/report",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(user_rate_limit("reviews:report", limit=20, window_s=3600))],
)
async def report_review(
    review_id: uuid.UUID, data: ReportIn, user: CurrentUser, session: SessionDep
) -> dict[str, str]:
    svc = ReviewService(session)
    await svc.report(review_id, user, data)
    await _commit_and_reindex(session, svc)
    return {"status": "received"}


@router.post(
    "/reviews/{review_id}/images",
    response_model=ReviewImageOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(user_rate_limit("reviews:images", limit=30, window_s=3600))],
)
async def upload_review_image(
    review_id: uuid.UUID, user: CurrentUser, session: SessionDep, file: Annotated[UploadFile, File()]
) -> ReviewImageOut:
    max_bytes = get_settings().reviews_image_max_mb * 1024 * 1024
    data = await file.read(max_bytes + 1)  # never read more than the limit into memory
    if len(data) > max_bytes:
        raise AppError(f"Image larger than {get_settings().reviews_image_max_mb} MB")
    image = await ReviewService(session).add_image(review_id, user, data)
    notify_website_revalidate([REVIEWS])
    return ReviewImageOut(id=image.id, url=review_image_url(image.id), width=image.width, height=image.height)


@router.delete("/reviews/{review_id}/images/{image_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_review_image(
    review_id: uuid.UUID, image_id: uuid.UUID, user: CurrentUser, session: SessionDep
) -> Response:
    await ReviewService(session).remove_image(review_id, image_id, user)
    await session.commit()
    notify_website_revalidate([REVIEWS])
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/reviews/images/{image_id}", response_class=Response)
async def serve_review_image(image_id: uuid.UUID, session: SessionDep) -> Response:
    image = await session.get(ReviewImage, image_id)
    review = await session.get(Review, image.review_id) if image else None
    if not image or not review or review.status != ReviewStatus.APPROVED:
        raise NotFoundError("Image not found")
    storage = get_review_storage()
    headers = {"Cache-Control": "public, max-age=86400", "ETag": f'"{image.storage_key}"'}
    path = storage.local_path(image.storage_key)
    if path is not None and path.is_file():
        return FileResponse(path, media_type="image/webp", headers=headers)
    data = await storage.get(image.storage_key)
    if data is None:
        raise NotFoundError("Image not found")
    return Response(data, media_type="image/webp", headers=headers)
