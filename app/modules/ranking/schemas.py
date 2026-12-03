import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.modules.ranking.factors import validate_weights


class RankingRuleIn(BaseModel):
    name: str = Field(min_length=2, max_length=100)
    description: str | None = Field(default=None, max_length=500)
    category_id: uuid.UUID | None = None  # None = default rule for all categories
    weights: dict[str, float]

    @field_validator("weights")
    @classmethod
    def _weights(cls, v: dict[str, float]) -> dict[str, float]:
        return validate_weights(v)


class RankingRuleUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=100)
    description: str | None = Field(default=None, max_length=500)
    weights: dict[str, float] | None = None
    is_active: bool | None = None

    @field_validator("weights")
    @classmethod
    def _weights(cls, v: dict[str, float] | None) -> dict[str, float] | None:
        return validate_weights(v) if v is not None else None


class RankingRuleOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    description: str | None
    scope_key: str
    category_id: uuid.UUID | None
    weights: dict[str, float]
    is_active: bool
    updated_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


class RankingHistoryPoint(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    score: float
    rule_id: uuid.UUID | None
    computed_at: datetime


class RankingExplanation(BaseModel):
    product_id: uuid.UUID
    score: float
    rule: RankingRuleOut | None
    factors: dict[str, float]  # normalized 0..1 inputs
    weights: dict[str, float]
    contributions: dict[str, float]  # share of the final score per factor
    computed_at: datetime
    history: list[RankingHistoryPoint]


class RankingMLConfigIn(BaseModel):
    model_id: uuid.UUID | None = None
    alpha: float = Field(default=0.0, ge=0, le=0.5)  # share of the score from the learned model
    auto_update: bool = False  # weekly retrain replaces the model if it passes validation
