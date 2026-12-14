import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import func, select

from app.core.deps import SessionDep, require_permission
from app.core.website_cache import CATALOG, PRODUCT, REVIEWS, notify_website_revalidate
from app.modules.reviews.models import ModerationLog, ReportStatus, Review, ReviewReport, ReviewStatus
from app.modules.reviews.schemas import (
    AdminReviewOut,
    ModerateIn,
    ModerationLogOut,
    Page,
    ReportOut,
    ResolveReportIn,
    ReviewImportIn,
)
from app.modules.reviews.service import ReviewService
from app.modules.users.models import User
from app.workers.dispatch import enqueue_search_index

router = APIRouter(prefix="/admin", tags=["admin: reviews"])

CanRead = Annotated[User, Depends(require_permission("reviews:read"))]
CanModerate = Annotated[User, Depends(require_permission("reviews:moderate"))]
Limit = Annotated[int, Query(ge=1, le=200)]
Offset = Annotated[int, Query(ge=0)]


async def _admin_out(svc: ReviewService, reviews: list[Review]) -> list[AdminReviewOut]:
    return [r for r in await svc.to_out(reviews, AdminReviewOut) if isinstance(r, AdminReviewOut)]


@router.get("/reviews", response_model=Page[AdminReviewOut])
async def list_reviews(
    _: CanRead,
    session: SessionDep,
    status_: Annotated[ReviewStatus | None, Query(alias="status")] = None,
    product_id: uuid.UUID | None = None,
    reported: bool | None = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> Page[AdminReviewOut]:
    q = select(Review)
    if status_:
        q = q.where(Review.status == status_)
    if product_id:
        q = q.where(Review.product_id == product_id)
    if reported is not None:
        q = q.where(Review.open_report_count > 0 if reported else Review.open_report_count == 0)
    total = await session.scalar(select(func.count()).select_from(q.subquery())) or 0
    # Oldest pending first so the moderation queue is FIFO.
    rows = list(await session.scalars(q.order_by(Review.created_at.asc()).limit(limit).offset(offset)))
    return Page(items=await _admin_out(ReviewService(session), rows), total=total, limit=limit, offset=offset)


@router.post("/reviews/{review_id}/moderate", response_model=AdminReviewOut)
async def moderate(
    review_id: uuid.UUID, data: ModerateIn, admin: CanModerate, session: SessionDep
) -> AdminReviewOut:
    svc = ReviewService(session)
    review = await svc.moderate(review_id, admin, data.action, data.reason)
    out = (await _admin_out(svc, [review]))[0]
    await session.commit()
    enqueue_search_index(svc.touched_products)
    notify_website_revalidate([REVIEWS, CATALOG, PRODUCT])
    return out


@router.get("/reviews/{review_id}/logs", response_model=list[ModerationLogOut])
async def moderation_logs(review_id: uuid.UUID, _: CanRead, session: SessionDep) -> list[ModerationLogOut]:
    rows = await session.scalars(
        select(ModerationLog).where(ModerationLog.review_id == review_id).order_by(ModerationLog.id)
    )
    return [ModerationLogOut.model_validate(r) for r in rows]


@router.get("/review-reports", response_model=Page[ReportOut])
async def list_reports(
    _: CanRead,
    session: SessionDep,
    status_: Annotated[ReportStatus | None, Query(alias="status")] = ReportStatus.OPEN,
    limit: Limit = 50,
    offset: Offset = 0,
) -> Page[ReportOut]:
    q = select(ReviewReport)
    if status_:
        q = q.where(ReviewReport.status == status_)
    total = await session.scalar(select(func.count()).select_from(q.subquery())) or 0
    rows = await session.scalars(q.order_by(ReviewReport.created_at.asc()).limit(limit).offset(offset))
    return Page(items=[ReportOut.model_validate(r) for r in rows], total=total, limit=limit, offset=offset)


@router.post("/review-reports/{report_id}/resolve", response_model=ReportOut)
async def resolve_report(
    report_id: uuid.UUID, data: ResolveReportIn, admin: CanModerate, session: SessionDep
) -> ReportOut:
    svc = ReviewService(session)
    report = await svc.resolve_report(report_id, admin, data.action, data.reason)
    out = ReportOut.model_validate(report)
    await session.commit()
    enqueue_search_index(svc.touched_products)
    notify_website_revalidate([REVIEWS, CATALOG, PRODUCT])
    return out


@router.post("/reviews/import", status_code=status.HTTP_201_CREATED)
async def import_reviews(data: ReviewImportIn, admin: CanModerate, session: SessionDep) -> dict[str, int]:
    svc = ReviewService(session)
    result = await svc.import_reviews(
        admin,
        data.product_id,
        data.source_name,
        str(data.source_url) if data.source_url else None,
        data.authorization_reference,
        data.reviews,
    )
    await session.commit()
    enqueue_search_index(svc.touched_products)
    return result
