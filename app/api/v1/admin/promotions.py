"""Seasonal promotions (admin portal): lift stores / categories / keywords up the rankings."""

import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy import select

from app.core.deps import SessionDep, require_permission
from app.core.website_cache import CATALOG, PROMOTIONS, notify_website_revalidate
from app.modules.catalog.models import Product
from app.modules.promotions.models import Promotion
from app.modules.promotions.schemas import PromotionFields, PromotionOut, PromotionPreview, PromotionUpdate
from app.modules.promotions.service import PromotionService, promotion_filter, state_of
from app.modules.search.client import get_client, products_alias
from app.modules.users.models import User

router = APIRouter(prefix="/admin/promotions", tags=["admin: promotions"])

CanRead = Annotated[User, Depends(require_permission("catalog:read"))]
CanManage = Annotated[User, Depends(require_permission("catalog:manage"))]


async def _out(session: SessionDep, *promos: Promotion) -> list[PromotionOut]:
    ids = {uuid.UUID(i) for p in promos for i in p.products}
    names = (
        {
            str(i): t
            for i, t in await session.execute(select(Product.id, Product.title).where(Product.id.in_(ids)))
        }
        if ids
        else {}
    )
    now = datetime.now(UTC)
    return [
        PromotionOut(
            id=p.id,
            state=state_of(p, now),
            created_at=p.created_at,
            product_names={i: names[i] for i in p.products if i in names},
            **{k: getattr(p, k) for k in PromotionFields.model_fields},
        )
        for p in promos
    ]


@router.get("", response_model=list[PromotionOut])
async def list_promotions(_: CanRead, session: SessionDep) -> list[PromotionOut]:
    return await _out(session, *await PromotionService(session).list_all())


@router.post("/preview", response_model=PromotionPreview)
async def preview_promotion(data: PromotionFields, _: CanRead) -> PromotionPreview:
    """How many products (and which) this setup would lift, before saving it."""
    promo = Promotion(**data.model_dump())
    body = {
        "size": 6,
        "track_total_hits": True,
        "_source": ["title"],
        "query": {"bool": {"filter": [promotion_filter(promo), {"term": {"in_stock": True}}]}},
        "sort": [{"popularity": "desc"}],
    }
    try:
        resp = await get_client().search(index=products_alias(), body=body)
    except Exception:
        return PromotionPreview(count=0, sample=[])
    hits = resp["hits"]
    return PromotionPreview(
        count=hits["total"]["value"], sample=[h["_source"]["title"] for h in hits["hits"]]
    )


@router.post("", response_model=PromotionOut, status_code=status.HTTP_201_CREATED)
async def create_promotion(data: PromotionFields, _: CanManage, session: SessionDep) -> PromotionOut:
    promo = await PromotionService(session).create(data)
    await session.commit()
    notify_website_revalidate([PROMOTIONS, CATALOG])
    return (await _out(session, promo))[0]


@router.patch("/{promo_id}", response_model=PromotionOut)
async def update_promotion(
    promo_id: uuid.UUID, data: PromotionUpdate, _: CanManage, session: SessionDep
) -> PromotionOut:
    promo = await PromotionService(session).update(promo_id, data)
    await session.commit()
    notify_website_revalidate([PROMOTIONS, CATALOG])
    return (await _out(session, promo))[0]


@router.delete("/{promo_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_promotion(promo_id: uuid.UUID, _: CanManage, session: SessionDep) -> Response:
    await PromotionService(session).delete(promo_id)
    await session.commit()
    notify_website_revalidate([PROMOTIONS, CATALOG])
    return Response(status_code=status.HTTP_204_NO_CONTENT)
