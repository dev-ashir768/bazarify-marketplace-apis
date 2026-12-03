import pytest

from app.modules.ranking.factors import (
    DEFAULT_WEIGHTS,
    FACTORS,
    FactorInputs,
    compute_factors,
    validate_weights,
    weighted_score,
)


def test_all_factors_normalized_0_to_1() -> None:
    extremes = [
        FactorInputs(),
        FactorInputs(
            rating_adjusted=5,
            review_count=10_000,
            popularity_score=50,
            max_popularity=50,
            purchases_30d=99,
            max_purchases=99,
            price_percentile=0,
            in_stock=True,
            offer_count=10,
            image_quality="approved",
            views_30d=10,
            clicks_30d=500,
            carts_30d=500,
            wishlist_30d=500,
            age_days=0,
        ),
    ]
    for inputs in extremes:
        f = compute_factors(inputs)
        assert set(f) == set(FACTORS)
        assert all(0 <= v <= 1 for v in f.values()), f


def test_factor_shapes() -> None:
    f = compute_factors(FactorInputs(review_count=20, in_stock=True, offer_count=1, price_percentile=0.25))
    assert f["review_confidence"] == pytest.approx(0.632, abs=1e-3)
    assert f["availability"] == 0.7  # in stock, single offer
    assert f["price_competitiveness"] == 0.75
    assert compute_factors(FactorInputs(in_stock=True, offer_count=3))["availability"] == 1.0
    assert compute_factors(FactorInputs(price_percentile=None))["price_competitiveness"] == 0.5  # unknown
    assert compute_factors(FactorInputs(image_quality="degraded"))["image_quality"] == 0.5


def test_weighted_score_is_explainable() -> None:
    factors = compute_factors(FactorInputs(rating_adjusted=4.5, in_stock=True, image_quality="approved"))
    score, contributions = weighted_score(factors, DEFAULT_WEIGHTS)
    assert 0 < score < 1
    assert sum(contributions.values()) == pytest.approx(score, abs=1e-3)
    only_price = weighted_score(factors, {"price_competitiveness": 1.0})
    assert only_price[0] == factors["price_competitiveness"]


@pytest.mark.parametrize("weights", [{"made_up": 1.0}, {"rating": -1.0}, {"rating": 0.0}])
def test_invalid_weights_rejected(weights: dict[str, float]) -> None:
    with pytest.raises(ValueError):
        validate_weights(weights)


def test_validate_fills_missing_factors_with_zero() -> None:
    assert validate_weights({"rating": 2})["sales"] == 0.0
