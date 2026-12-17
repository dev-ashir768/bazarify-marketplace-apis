from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from app.modules.promotions.models import Promotion, PromotionStrength
from app.modules.promotions.schemas import PromotionFields
from app.modules.promotions.service import promotion_filter, state_of


def _promo(**kw: object) -> Promotion:
    base = dict(
        name="Ramadan",
        strength=PromotionStrength.MEDIUM,
        stores=[],
        categories=[],
        keywords=[],
        is_active=True,
    )
    return Promotion(**{**base, **kw})


def test_needs_a_target() -> None:
    with pytest.raises(ValidationError):
        PromotionFields(name="x")


def test_end_must_follow_start() -> None:
    now = datetime.now(UTC)
    with pytest.raises(ValidationError):
        PromotionFields(name="x", keywords=["cap"], starts_at=now, ends_at=now - timedelta(days=1))


def test_filter_combines_store_and_keywords() -> None:
    f = promotion_filter(_promo(stores=["noor-e-ilaham"], keywords=["cap", "prayer mat"]))
    must = f["bool"]["filter"]
    assert must[0]["bool"]["should"] == [{"terms": {"stores": ["noor-e-ilaham"]}}]
    assert len(must[1]["bool"]["should"]) == 2


def test_state() -> None:
    now = datetime.now(UTC)
    assert state_of(_promo(keywords=["a"]), now) == "live"
    assert state_of(_promo(is_active=False), now) == "off"
    assert state_of(_promo(starts_at=now + timedelta(days=1)), now) == "scheduled"
    assert state_of(_promo(ends_at=now - timedelta(days=1)), now) == "ended"
