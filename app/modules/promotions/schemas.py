import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.modules.promotions.models import PromotionStrength
from app.modules.search.schemas import SearchItem

PromotionState = Literal["live", "scheduled", "ended", "off"]


def _clean(values: list[str]) -> list[str]:
    return list(dict.fromkeys(v.strip() for v in values if v and v.strip()))


class PromotionFields(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    strength: PromotionStrength = PromotionStrength.MEDIUM
    stores: list[str] = Field(default_factory=list, max_length=50)  # store slugs
    categories: list[str] = Field(default_factory=list, max_length=50)  # category paths
    keywords: list[str] = Field(default_factory=list, max_length=30)
    products: list[str] = Field(default_factory=list, max_length=200)  # product ids
    is_active: bool = True
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    show_on_home: bool = False
    home_title: str | None = Field(default=None, max_length=80)
    home_limit: int = Field(default=10, ge=4, le=20)

    @field_validator("stores", "categories", "keywords", "products")
    @classmethod
    def _strip(cls, v: list[str]) -> list[str]:
        return _clean(v)

    @model_validator(mode="after")
    def _check(self) -> "PromotionFields":
        if not (self.stores or self.categories or self.keywords or self.products):
            raise ValueError("Choose at least one store, category, keyword or product to promote")
        if self.starts_at and self.ends_at and self.ends_at <= self.starts_at:
            raise ValueError("The end date must be after the start date")
        return self


class PromotionUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    strength: PromotionStrength | None = None
    stores: list[str] | None = None
    categories: list[str] | None = None
    keywords: list[str] | None = None
    products: list[str] | None = None
    is_active: bool | None = None
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    show_on_home: bool | None = None
    home_title: str | None = Field(default=None, max_length=80)
    home_limit: int | None = Field(default=None, ge=4, le=20)


class PromotionOut(PromotionFields):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    stores: list[str]
    categories: list[str]
    keywords: list[str]
    products: list[str]
    product_names: dict[str, str] = Field(default_factory=dict)  # id -> title, for the portal chips
    state: PromotionState
    created_at: datetime


class PromotionShelf(BaseModel):
    id: str
    title: str
    items: list[SearchItem]


class PromotionPreview(BaseModel):
    count: int  # products this promotion would lift right now
    sample: list[str]  # a few of their titles
