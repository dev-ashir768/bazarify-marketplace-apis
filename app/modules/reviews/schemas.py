import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator

from app.modules.reviews.models import ReportReason, ReportStatus, ReviewSource, ReviewStatus

ReviewSort = Literal["newest", "helpful", "rating_high", "rating_low"]


def _clean(v: str | None) -> str | None:
    return " ".join(v.split()) if v else v


class ReviewIn(BaseModel):
    rating: int = Field(ge=1, le=5)
    title: str | None = Field(default=None, max_length=150)
    body: str = Field(min_length=10, max_length=5000)

    @field_validator("title")
    @classmethod
    def _norm_title(cls, v: str | None) -> str | None:
        return _clean(v)


class ReviewUpdate(BaseModel):
    rating: int | None = Field(default=None, ge=1, le=5)
    title: str | None = Field(default=None, max_length=150)
    body: str | None = Field(default=None, min_length=10, max_length=5000)


class ReviewImageOut(BaseModel):
    id: uuid.UUID
    url: str
    width: int
    height: int


class Attribution(BaseModel):
    source_name: str
    source_url: str | None


class ReviewOut(BaseModel):
    id: uuid.UUID
    product_id: uuid.UUID
    rating: int
    title: str | None
    body: str
    author: str
    verified_purchase: bool
    helpful_count: int
    unhelpful_count: int
    images: list[ReviewImageOut]
    attribution: Attribution | None  # set for authorized third-party imports
    created_at: datetime
    edited_at: datetime | None


class MyReviewOut(ReviewOut):
    status: ReviewStatus
    moderation_reason: str | None


class RatingSummary(BaseModel):
    product_id: uuid.UUID
    review_count: int
    rating_avg: float
    rating_adjusted: float  # confidence-adjusted (Bayesian); used for ranking/sorting
    distribution: dict[int, int]  # stars -> count
    verified_count: int


class ReviewPage(BaseModel):
    summary: RatingSummary
    items: list[ReviewOut]
    total: int
    limit: int
    offset: int


class VoteIn(BaseModel):
    helpful: bool


class ReportIn(BaseModel):
    reason: ReportReason
    comment: str | None = Field(default=None, max_length=1000)


# Admin ---------------------------------------------------------------------
class AdminReviewOut(MyReviewOut):
    user_id: uuid.UUID | None
    source: ReviewSource
    open_report_count: int
    source_authorization: str | None


class ModerateIn(BaseModel):
    action: Literal["approve", "reject", "hide"]
    reason: str | None = Field(default=None, max_length=500)


class ModerationLogOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    actor_id: uuid.UUID | None
    action: str
    from_status: str | None
    to_status: str | None
    reason: str | None
    created_at: datetime


class ReportOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    review_id: uuid.UUID
    user_id: uuid.UUID
    reason: ReportReason
    comment: str | None
    status: ReportStatus
    resolved_by: uuid.UUID | None
    resolved_at: datetime | None
    created_at: datetime


class ResolveReportIn(BaseModel):
    action: Literal["uphold", "dismiss"]
    reason: str | None = Field(default=None, max_length=500)


class ImportedReviewIn(BaseModel):
    external_review_id: str = Field(min_length=1, max_length=255)
    rating: int = Field(ge=1, le=5)
    title: str | None = Field(default=None, max_length=150)
    body: str = Field(min_length=1, max_length=5000)
    author_display_name: str = Field(min_length=1, max_length=100)
    created_at: datetime | None = None


class ReviewImportIn(BaseModel):
    """Third-party reviews may only be imported with explicit authorization (SRS 10)."""

    product_id: uuid.UUID
    source_name: str = Field(min_length=2, max_length=100)
    source_url: HttpUrl | None = None
    authorization_reference: str = Field(
        min_length=3, max_length=300, description="Contract/permission reference that authorizes this import"
    )
    reviews: list[ImportedReviewIn] = Field(min_length=1, max_length=500)


class Page[T](BaseModel):
    items: list[T]
    total: int
    limit: int
    offset: int
