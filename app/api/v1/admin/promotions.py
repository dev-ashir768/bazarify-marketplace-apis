"""Seasonal promotions (admin portal): lift stores / categories / keywords up the rankings."""

import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Response, status

from app.core.deps import SessionDep, require_permission
from app.core.website_cache import CATALOG, PROMOTIONS, notify_website_revalidate
from app.modules.promotions.models import Promotion
from app.modules.promotions.schemas import PromotionFields, PromotionOut, PromotionUpdate
from app.modules.promotions.service import PromotionService, state_of
from app.modules.users.models import User

router = APIRouter(prefix="/admin/promotions", tags=["admin: promotions"])

CanRead = Annotated[User, Depends(require_permission("catalog:read"))]
CanManage = Annotated[User, Depends(require_permission("catalog:manage"))]


def _out(p: Promotion) -> PromotionOut:
    data = {k: getattr(p, k) for k in PromotionFields.model_fields}
    return PromotionOut(id=p.id, state=state_of(p, datetime.now(UTC)), created_at=p.created_at, **data)


@router.get("", response_model=list[PromotionOut])
async def list_promotions(_: CanRead, session: SessionDep) -> list[PromotionOut]:
    return [_out(p) for p in await PromotionService(session).list_all()]


@router.post("", response_model=PromotionOut, status_code=status.HTTP_201_CREATED)
async def create_promotion(data: PromotionFields, _: CanManage, session: SessionDep) -> PromotionOut:
    promo = await PromotionService(session).create(data)
    await session.commit()
    notify_website_revalidate([PROMOTIONS, CATALOG])
    return _out(promo)


@router.patch("/{promo_id}", response_model=PromotionOut)
async def update_promotion(
    promo_id: uuid.UUID, data: PromotionUpdate, _: CanManage, session: SessionDep
) -> PromotionOut:
    promo = await PromotionService(session).update(promo_id, data)
    await session.commit()
    notify_website_revalidate([PROMOTIONS, CATALOG])
    return _out(promo)


@router.delete("/{promo_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_promotion(promo_id: uuid.UUID, _: CanManage, session: SessionDep) -> Response:
    await PromotionService(session).delete(promo_id)
    await session.commit()
    notify_website_revalidate([PROMOTIONS, CATALOG])
    return Response(status_code=status.HTTP_204_NO_CONTENT)
