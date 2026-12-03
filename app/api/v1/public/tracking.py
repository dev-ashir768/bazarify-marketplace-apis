"""Behavior tracking + wishlist (SRS 13, 18). Anonymous visitors send `X-Session-Id`."""

import uuid

from fastapi import APIRouter, Request, Response, status

from app.core.deps import CurrentUser, OptionalUser, SessionDep, VisitorSession
from app.core.exceptions import AppError, NotFoundError
from app.core.rate_limit import RateLimitedError, hit
from app.modules.catalog.schemas import ProductListItem
from app.modules.recommendations.service import RecommendationService
from app.modules.search.client import get_client
from app.modules.tracking.schemas import EventBatchIn, EventBatchOut
from app.modules.tracking.service import TrackingService, owner_key

router = APIRouter(tags=["tracking"])


@router.post("/events", response_model=EventBatchOut, status_code=status.HTTP_202_ACCEPTED)
async def track_events(
    data: EventBatchIn, request: Request, user: OptionalUser, session_id: VisitorSession, session: SessionDep
) -> EventBatchOut:
    if user is None and session_id is None:
        raise AppError("Send X-Session-Id for anonymous tracking")
    ident = f"u:{user.id}" if user else f"s:{session_id}:{request.client.host if request.client else ''}"
    if not await hit("events", ident, limit=600, window_s=3600):
        raise RateLimitedError("Too many events")
    result = await TrackingService(session).ingest(data.events, user.id if user else None, session_id)
    return EventBatchOut(**result)


@router.get("/recommendations/recently-viewed", response_model=list[ProductListItem])
async def recently_viewed(
    user: OptionalUser, session_id: VisitorSession, session: SessionDep, limit: int = 12
) -> list[ProductListItem]:
    owner = owner_key(user.id if user else None, session_id)
    ids = await TrackingService(session).recently_viewed(owner, min(limit, 50))
    return await RecommendationService(session, get_client()).to_items(ids, limit)


@router.get("/users/wishlist", response_model=list[ProductListItem])
async def get_wishlist(user: CurrentUser, session: SessionDep) -> list[ProductListItem]:
    ids = await TrackingService(session).wishlist_ids(user.id)
    return await RecommendationService(session, get_client()).to_items(ids, limit=500)


@router.put("/users/wishlist/{product_id}", status_code=status.HTTP_204_NO_CONTENT)
async def add_to_wishlist(product_id: uuid.UUID, user: CurrentUser, session: SessionDep) -> Response:
    if not await TrackingService(session).wishlist_add(user.id, product_id):
        raise NotFoundError("Product not found")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/users/wishlist/{product_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_from_wishlist(product_id: uuid.UUID, user: CurrentUser, session: SessionDep) -> Response:
    await TrackingService(session).wishlist_remove(user.id, product_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
