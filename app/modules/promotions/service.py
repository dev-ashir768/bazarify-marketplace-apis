import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import NotFoundError
from app.modules.promotions.models import STRENGTH_WEIGHT, Promotion
from app.modules.promotions.schemas import PromotionFields, PromotionState, PromotionUpdate


@dataclass(frozen=True, slots=True)
class Boost:
    filter: dict[str, Any]
    weight: float


def state_of(p: Promotion, now: datetime) -> PromotionState:
    if not p.is_active:
        return "off"
    if p.starts_at and p.starts_at > now:
        return "scheduled"
    if p.ends_at and p.ends_at <= now:
        return "ended"
    return "live"


def promotion_filter(p: Promotion) -> dict[str, Any]:
    """OpenSearch filter matching the products this promotion lifts."""
    targets: list[dict[str, Any]] = []
    if p.stores:
        targets.append({"terms": {"stores": list(p.stores)}})
    targets.extend({"term": {"category.ancestors": c.strip("/")}} for c in p.categories)
    must: list[dict[str, Any]] = []
    if targets:
        must.append({"bool": {"should": targets, "minimum_should_match": 1}})
    if p.keywords:
        must.append(
            {
                "bool": {
                    "should": [{"match": {"title": {"query": k, "operator": "and"}}} for k in p.keywords],
                    "minimum_should_match": 1,
                }
            }
        )
    rule: dict[str, Any] = {"bool": {"filter": must}}
    picked = list(p.products or [])
    if not picked:
        return rule
    # hand-picked products always count, whatever the store/keyword rule says
    alternatives: list[dict[str, Any]] = [{"terms": {"id": picked}}]
    if must:
        alternatives.append(rule)
    return {"bool": {"should": alternatives, "minimum_should_match": 1}}


_CACHE_TTL_S = 30.0
_cache: tuple[float, list[Boost]] | None = None


def clear_boost_cache() -> None:
    global _cache
    _cache = None


async def active_boosts(session: AsyncSession) -> list[Boost]:
    """Boosts for live promotions; cached briefly because every search asks."""
    global _cache
    if _cache and time.monotonic() - _cache[0] < _CACHE_TTL_S:
        return _cache[1]
    now = datetime.now(UTC)
    rows = await session.scalars(select(Promotion).where(Promotion.is_active.is_(True)))
    boosts = [
        Boost(promotion_filter(p), STRENGTH_WEIGHT[p.strength]) for p in rows if state_of(p, now) == "live"
    ]
    _cache = (time.monotonic(), boosts)
    return boosts


class PromotionService:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def list_all(self) -> list[Promotion]:
        return list(await self.s.scalars(select(Promotion).order_by(Promotion.created_at.desc())))

    async def live_on_home(self) -> list[Promotion]:
        now = datetime.now(UTC)
        rows = await self.s.scalars(
            select(Promotion).where(Promotion.is_active.is_(True), Promotion.show_on_home.is_(True))
        )
        return [p for p in rows if state_of(p, now) == "live"]

    async def get(self, promo_id: uuid.UUID) -> Promotion:
        promo = await self.s.get(Promotion, promo_id)
        if not promo:
            raise NotFoundError("Promotion not found")
        return promo

    async def create(self, data: PromotionFields) -> Promotion:
        promo = Promotion(**data.model_dump())
        self.s.add(promo)
        await self.s.flush()
        clear_boost_cache()
        return promo

    async def update(self, promo_id: uuid.UUID, data: PromotionUpdate) -> Promotion:
        promo = await self.get(promo_id)
        changes = data.model_dump(exclude_unset=True)
        merged = PromotionFields.model_validate({**_as_dict(promo), **changes})  # same rules as create
        for key, value in merged.model_dump().items():
            setattr(promo, key, value)
        await self.s.flush()
        clear_boost_cache()
        return promo

    async def delete(self, promo_id: uuid.UUID) -> None:
        await self.s.delete(await self.get(promo_id))
        await self.s.flush()
        clear_boost_cache()


def _as_dict(p: Promotion) -> dict[str, Any]:
    return {k: getattr(p, k) for k in PromotionFields.model_fields}
