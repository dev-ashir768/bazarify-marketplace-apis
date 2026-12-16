import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.core.deps import SessionDep, require_permission
from app.core.exceptions import NotFoundError
from app.modules.catalog.models import Category, Product, ProductStatus
from app.modules.catalog.repository import CatalogRepository
from app.modules.catalog.schemas import ProductListItem
from app.modules.catalog.service import CatalogService
from app.modules.ranking import ml
from app.modules.ranking.models import ModelVersion, ProductRanking, RankingRule
from app.modules.ranking.schemas import (
    RankingExplanation,
    RankingMLConfigIn,
    RankingRuleIn,
    RankingRuleOut,
    RankingRuleUpdate,
)
from app.modules.ranking.service import RankingRuleService
from app.modules.recommendations.models import RecommendationResult
from app.modules.recommendations.service import RecommendationService
from app.modules.recommendations.settings import (
    ForYouSettings,
    ForYouSettingsUpdate,
    get_for_you_settings,
    set_for_you_settings,
)
from app.modules.search.client import get_client
from app.modules.tracking.models import ProductStats
from app.modules.tracking.service import owner_key
from app.modules.users.models import User
from app.workers.celery_app import celery_app

router = APIRouter(prefix="/admin", tags=["admin: ranking & recommendations"])

CanRead = Annotated[User, Depends(require_permission("catalog:read"))]
CanManage = Annotated[User, Depends(require_permission("catalog:manage"))]
TASKS = "app.modules.ranking.tasks."


@router.get("/ranking-rules", response_model=list[RankingRuleOut])
async def list_rules(_: CanRead, session: SessionDep) -> list[RankingRuleOut]:
    return await RankingRuleService(session).list_rules()


@router.post("/ranking-rules", response_model=RankingRuleOut, status_code=status.HTTP_201_CREATED)
async def create_rule(data: RankingRuleIn, user: CanManage, session: SessionDep) -> RankingRuleOut:
    svc = RankingRuleService(session)
    rule = await svc.create(data, user)
    out = RankingRuleOut.model_validate(rule)
    path = await svc.scope_path(rule)
    await session.commit()
    celery_app.send_task(TASKS + "recompute_rankings", kwargs={"category_path": path})
    return out


@router.patch("/ranking-rules/{rule_id}", response_model=RankingRuleOut)
async def update_rule(
    rule_id: uuid.UUID, data: RankingRuleUpdate, user: CanManage, session: SessionDep
) -> RankingRuleOut:
    svc = RankingRuleService(session)
    rule = await svc.update(rule_id, data, user)
    out = RankingRuleOut.model_validate(rule)
    path = await svc.scope_path(rule)
    await session.commit()
    celery_app.send_task(TASKS + "recompute_rankings", kwargs={"category_path": path})
    return out


class RankedFactor(BaseModel):
    factor: str
    value: float
    contribution: float


class RankedProduct(BaseModel):
    product_id: uuid.UUID
    title: str
    slug: str
    image_url: str | None
    category: str | None
    in_stock: bool
    score: float
    rule: str | None  # None = built-in default weights
    top_factors: list[RankedFactor]  # biggest contributions first
    computed_at: datetime


class RankedPage(BaseModel):
    items: list[RankedProduct]
    total: int
    limit: int
    offset: int


@router.get("/rankings", response_model=RankedPage)
async def list_rankings(
    _: CanRead,
    session: SessionDep,
    q: Annotated[str | None, Query(max_length=200)] = None,
    category_id: uuid.UUID | None = None,
    sort: Literal["score_desc", "score_asc"] = "score_desc",
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> RankedPage:
    """Every ranked product with its score, so admins can scan the order instead of searching one by one."""
    query = (
        select(Product, ProductRanking)
        .join(ProductRanking, ProductRanking.product_id == Product.id)
        .where(Product.status.not_in((ProductStatus.MERGED,)))
    )
    if q:
        query = query.where(Product.title.ilike(f"%{q.strip()}%"))
    if category_id:
        cat = await session.get(Category, category_id)
        if not cat:
            raise NotFoundError("Category not found")
        query = query.join(Category, Category.id == Product.category_id).where(
            (Category.path == cat.path) | Category.path.like(cat.path + "/%")
        )
    total = await session.scalar(select(func.count()).select_from(query.subquery())) or 0
    order = ProductRanking.score.desc() if sort == "score_desc" else ProductRanking.score.asc()
    rows = (await session.execute(query.order_by(order, Product.id).limit(limit).offset(offset))).all()

    products = [p for p, _ in rows]
    shaped = {
        i.id: i
        for i in await CatalogService(CatalogRepository(session))._list_items(products, ProductListItem)
    }
    rule_ids = {r.rule_id for _, r in rows if r.rule_id}
    rules = (
        dict(
            (
                await session.execute(
                    select(RankingRule.id, RankingRule.name).where(RankingRule.id.in_(rule_ids))
                )
            )
            .tuples()
            .all()
        )
        if rule_ids
        else {}
    )
    items = []
    for p, r in rows:
        item = shaped.get(p.id)
        top = sorted((r.contributions or {}).items(), key=lambda kv: kv[1], reverse=True)[:3]
        items.append(
            RankedProduct(
                product_id=p.id,
                title=p.title,
                slug=p.slug,
                image_url=item.image_url if item else None,
                category=item.category.name if item and item.category else None,
                in_stock=p.in_stock,
                score=r.score,
                rule=rules.get(r.rule_id) if r.rule_id else None,
                top_factors=[
                    RankedFactor(factor=f, value=float((r.factors or {}).get(f, 0)), contribution=float(c))
                    for f, c in top
                    if c > 0
                ],
                computed_at=r.computed_at,
            )
        )
    return RankedPage(items=items, total=total, limit=limit, offset=offset)


@router.get("/products/{product_id}/ranking", response_model=RankingExplanation)
async def explain_ranking(product_id: uuid.UUID, _: CanRead, session: SessionDep) -> RankingExplanation:
    return await RankingRuleService(session).explain(product_id)


@router.post("/ranking/recompute", status_code=status.HTTP_202_ACCEPTED)
async def recompute(_: CanManage) -> dict[str, str]:
    return {"task_id": celery_app.send_task(TASKS + "recompute_rankings").id}


@router.get("/recommendations")
async def recommendation_status(_: CanRead, session: SessionDep) -> dict[str, Any]:
    latest = {}
    for kind in ("ranking", "recommendations:related"):
        run = await session.scalar(
            select(ModelVersion)
            .where(ModelVersion.kind == kind)
            .order_by(ModelVersion.started_at.desc())
            .limit(1)
        )
        latest[kind] = (
            {
                "version": run.version,
                "status": run.status,
                "rows": run.rows,
                "started_at": run.started_at,
                "finished_at": run.finished_at,
            }
            if run
            else None
        )
    related_rows = await session.scalar(select(func.count()).where(RecommendationResult.kind == "related"))
    stats_updated = await session.scalar(select(func.max(ProductStats.updated_at)))
    return {
        "runs": latest,
        "related_pairs": related_rows,
        "products_with_engagement": await session.scalar(
            select(func.count()).where(ProductStats.popularity_score > 0)
        ),
        "stats_updated_at": stats_updated,
        "for_you": (await get_for_you_settings(session)).model_dump(),
    }


@router.put("/recommendations/for-you", response_model=ForYouSettings)
async def update_for_you(data: ForYouSettingsUpdate, _: CanManage, session: SessionDep) -> ForYouSettings:
    out = await set_for_you_settings(session, data)
    await session.commit()
    return out


class ForYouPreviewIn(BaseModel):
    user_id: uuid.UUID | None = None
    email: str | None = Field(default=None, max_length=320)  # a customer, as admins know them
    owner: str | None = None  # raw tracking owner ("s:<session>" / "u:<user>") for anonymous visitors
    limit: int | None = Field(default=None, ge=1, le=50)


@router.post("/recommendations/for-you/preview")
async def preview_for_you(data: ForYouPreviewIn, _: CanRead, session: SessionDep) -> dict[str, Any]:
    cfg = await get_for_you_settings(session)
    if not cfg.enabled:
        return {"kind": "disabled", "items": [], "signals": {}}
    user_id, owner = data.user_id, data.owner
    customer: User | None = None
    if data.email:
        customer = await session.scalar(
            select(User).where(func.lower(User.email) == data.email.strip().lower())
        )
        if not customer:
            raise NotFoundError("No customer with that email")
        user_id = customer.id
    if user_id and not owner:
        owner = owner_key(user_id, None)  # their history, exactly as the storefront sees it
    limit = data.limit or cfg.default_limit
    svc = RecommendationService(session, get_client())
    ids, kind, signals = await svc.personalized_preview(user_id, owner, limit)
    items = await svc.to_items(ids, limit, in_stock_only=True)
    shown = {i.id for i in items}
    # Category ids -> names, so the preview reads "Clothes" instead of a UUID.
    cat_ids = {
        uuid.UUID(v["category_affinity"])
        for k, v in signals.items()
        if k in shown and v.get("category_affinity")
    }
    names = (
        dict(
            (await session.execute(select(Category.id, Category.name).where(Category.id.in_(cat_ids))))
            .tuples()
            .all()
        )
        if cat_ids
        else {}
    )
    out_signals: dict[str, Any] = {}
    for k, v in signals.items():
        if k not in shown:
            continue
        sig = dict(v)
        if sig.get("category_affinity"):
            sig["category_name"] = names.get(uuid.UUID(sig["category_affinity"]))
        out_signals[str(k)] = sig
    return {
        "kind": kind,
        "customer": {"id": str(customer.id), "email": customer.email, "name": customer.full_name}
        if customer
        else None,
        "items": items,
        "signals": out_signals,
    }


@router.post("/recommendations/recompute", status_code=status.HTTP_202_ACCEPTED)
async def recompute_recommendations(_: CanManage) -> dict[str, str]:
    """Refresh engagement stats, then related products (queued in that order)."""
    celery_app.send_task(TASKS + "refresh_product_stats")
    return {"task_id": celery_app.send_task(TASKS + "compute_related").id}


@router.get("/ranking/ml")
async def ml_status(_: CanRead, session: SessionDep) -> dict[str, Any]:
    """Active blend (model + alpha) and recent training runs with their validation metrics."""
    return {
        "config": await ml.get_config(session),
        "max_alpha": ml.MAX_ALPHA,
        "features": list(ml.FEATURES),
        "models": await ml.list_models(session),
    }


@router.post("/ranking/ml/train")
async def ml_train(_: CanManage, session: SessionDep) -> dict[str, Any]:
    """Train now (seconds even for large catalogs). Doesn't change ranking until activated."""
    run = await ml.train(session)
    await session.commit()
    return (await ml.list_models(session, limit=1))[0] | {"id": run.id}


@router.put("/ranking/ml")
async def ml_configure(data: RankingMLConfigIn, _: CanManage, session: SessionDep) -> dict[str, Any]:
    """Choose the model and its blend weight (alpha 0 = rules only). Rankings recompute after."""
    cfg = await ml.set_config(session, data.model_id, data.alpha, data.auto_update)
    await session.commit()
    celery_app.send_task(TASKS + "recompute_rankings")
    return cfg
