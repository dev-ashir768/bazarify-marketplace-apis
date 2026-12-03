import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError, ConflictError, NotFoundError
from app.modules.catalog.models import Category
from app.modules.ranking.factors import DEFAULT_WEIGHTS
from app.modules.ranking.models import DEFAULT_SCOPE, ProductRanking, ProductRankingHistory, RankingRule
from app.modules.ranking.schemas import (
    RankingExplanation,
    RankingHistoryPoint,
    RankingRuleIn,
    RankingRuleOut,
    RankingRuleUpdate,
)
from app.modules.users.models import User


class RankingRuleService:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def list_rules(self) -> list[RankingRuleOut]:
        rows = await self.s.scalars(
            select(RankingRule).order_by(RankingRule.scope_key, RankingRule.created_at)
        )
        return [RankingRuleOut.model_validate(r) for r in rows]

    async def scope_path(self, rule: RankingRule) -> str | None:
        """Category path the rule affects (None = all products)."""
        if rule.category_id is None:
            return None
        cat = await self.s.get(Category, rule.category_id)
        return cat.path if cat else None

    async def create(self, data: RankingRuleIn, user: User) -> RankingRule:
        if data.category_id and not await self.s.get(Category, data.category_id):
            raise AppError("Category not found")
        rule = RankingRule(
            name=data.name,
            description=data.description,
            category_id=data.category_id,
            scope_key=str(data.category_id) if data.category_id else DEFAULT_SCOPE,
            weights=data.weights,
            is_active=True,
            updated_by=user.id,
        )
        try:
            async with self.s.begin_nested():
                self.s.add(rule)
                await self.s.flush()
        except IntegrityError:
            raise ConflictError(
                "An active rule already exists for this scope; update or deactivate it"
            ) from None
        await self.s.refresh(rule)
        return rule

    async def update(self, rule_id: uuid.UUID, data: RankingRuleUpdate, user: User) -> RankingRule:
        rule = await self.s.get(RankingRule, rule_id)
        if not rule:
            raise NotFoundError("Ranking rule not found")
        if rule.scope_key == DEFAULT_SCOPE and data.is_active is False:
            raise AppError("The default rule can't be deactivated; change its weights instead")
        for key, value in data.model_dump(exclude_unset=True).items():
            setattr(rule, key, value)
        rule.updated_by = user.id
        try:
            async with self.s.begin_nested():
                await self.s.flush()
        except IntegrityError:
            raise ConflictError("Another active rule exists for this scope") from None
        await self.s.refresh(rule)
        return rule

    async def explain(self, product_id: uuid.UUID) -> RankingExplanation:
        ranking = await self.s.get(ProductRanking, product_id)
        if not ranking:
            raise NotFoundError("No ranking computed for this product yet")
        rule = await self.s.get(RankingRule, ranking.rule_id) if ranking.rule_id else None
        history = await self.s.scalars(
            select(ProductRankingHistory)
            .where(ProductRankingHistory.product_id == product_id)
            .order_by(ProductRankingHistory.computed_at.desc())
            .limit(30)
        )
        return RankingExplanation(
            product_id=product_id,
            score=ranking.score,
            rule=RankingRuleOut.model_validate(rule) if rule else None,
            factors=ranking.factors,
            weights=rule.weights if rule else DEFAULT_WEIGHTS,
            contributions=ranking.contributions,
            computed_at=ranking.computed_at,
            history=[RankingHistoryPoint.model_validate(h) for h in history],
        )
