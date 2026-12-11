import uuid
from datetime import datetime
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.modules.content.models import BannerPlacement


def _check_link(v: str | None) -> str | None:
    """Site-relative paths or http(s) URLs only: never javascript:, data: and the like."""
    if v is None:
        return None
    v = v.strip()
    if not v:
        return None
    if v.startswith("/") and not v.startswith("//"):
        return v
    if v.lower().startswith(("https://", "http://")):
        return v
    raise ValueError("Link must start with / (a page on the site) or https://")


class BannerFields(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    alt_text: str = Field(min_length=1, max_length=200)
    link_url: str | None = Field(default=None, max_length=1000)
    placement: BannerPlacement
    sort_order: int = Field(default=0, ge=0, le=10_000)
    is_active: bool = True
    starts_at: datetime | None = None
    ends_at: datetime | None = None

    _link = field_validator("link_url")(_check_link)

    @model_validator(mode="after")
    def _schedule(self) -> Self:
        if self.starts_at and self.ends_at and self.ends_at <= self.starts_at:
            raise ValueError("End time must be after the start time")
        return self


class BannerUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=120)
    alt_text: str | None = Field(default=None, min_length=1, max_length=200)
    link_url: str | None = Field(default=None, max_length=1000)
    placement: BannerPlacement | None = None
    sort_order: int | None = Field(default=None, ge=0, le=10_000)
    is_active: bool | None = None
    starts_at: datetime | None = None
    ends_at: datetime | None = None

    _link = field_validator("link_url")(_check_link)


class BannerOut(BaseModel):
    """Public shape: only what the storefront needs."""

    id: uuid.UUID
    alt_text: str
    link_url: str | None
    image_url: str
    width: int
    height: int


class StorefrontBanners(BaseModel):
    hero: list[BannerOut]
    side_top: list[BannerOut]
    side_bottom: list[BannerOut]


class AdminBannerOut(BannerOut):
    model_config = ConfigDict(from_attributes=True)

    title: str
    placement: BannerPlacement
    sort_order: int
    is_active: bool
    starts_at: datetime | None
    ends_at: datetime | None
    size_bytes: int
    live: bool  # active and inside its schedule right now
    created_at: datetime
    updated_at: datetime


class BannerSizeRule(BaseModel):
    min_width: int
    min_height: int
    ratio: float  # ideal width / height
    min_ratio: float
    max_ratio: float
