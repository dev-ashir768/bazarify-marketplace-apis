"""Rule-based ranking (SRS 11): each factor is normalized to 0..1, the score is the weighted mean.

    score = sum(weight_f * factor_f) / sum(weight_f)            (0..1)

Factors
  rating                  confidence-adjusted rating / 5
  review_confidence       1 - e^(-reviews/20): 0 reviews -> 0, 20 -> 0.63, 60 -> 0.95
  popularity              popularity_score relative to the most popular product (log scale)
  sales                   30-day purchases relative to the best seller (log scale; 0 until checkout)
  price_competitiveness   1 = cheapest in its category, 0 = most expensive
  availability            in stock (0.7) + more competing offers (up to 0.3)
  image_quality           approved primary image 1, low-res/blurry 0.5, none 0
  engagement              smoothed (clicks + 3*carts + 3*wishlists) per view
  freshness               e^(-age/90 days)

Search relevance is combined at query time: OpenSearch multiplies the text score by
(1 + in-stock boost + rank_score), so ranking never overrides what the customer typed.
"""

import math
from dataclasses import dataclass

FACTORS = (
    "rating",
    "review_confidence",
    "popularity",
    "sales",
    "price_competitiveness",
    "availability",
    "image_quality",
    "engagement",
    "freshness",
)

DEFAULT_WEIGHTS: dict[str, float] = {
    "rating": 3.0,
    "review_confidence": 1.0,
    "popularity": 2.0,
    "sales": 2.0,
    "price_competitiveness": 1.5,
    "availability": 2.0,
    "image_quality": 1.0,
    "engagement": 1.5,
    "freshness": 0.5,
}


@dataclass(frozen=True, slots=True)
class FactorInputs:
    rating_adjusted: float = 0.0
    review_count: int = 0
    popularity_score: float = 0.0
    max_popularity: float = 0.0
    purchases_30d: int = 0
    max_purchases: int = 0
    price_percentile: float | None = None  # 0 = cheapest in category, 1 = most expensive
    # percent_rank with higher-better DESC order: 0 = best in category, 1 = worst
    rating_percentile: float | None = None
    review_percentile: float | None = None
    in_stock: bool = False
    offer_count: int = 0
    image_quality: str = "none"  # "approved" | "degraded" | "none"
    views_30d: int = 0
    clicks_30d: int = 0
    carts_30d: int = 0
    wishlist_30d: int = 0
    age_days: float = 0.0


def _log_ratio(value: float, maximum: float) -> float:
    if maximum <= 0 or value <= 0:
        return 0.0
    return min(1.0, math.log1p(value) / math.log1p(maximum))


def compute_factors(i: FactorInputs) -> dict[str, float]:
    engagement_rate = (i.clicks_30d + 3 * i.carts_30d + 3 * i.wishlist_30d + 1) / (i.views_30d + 20)
    factors = {
        "rating": min(1.0, max(0.0, i.rating_adjusted / 5)),
        "review_confidence": 1 - math.exp(-i.review_count / 20),
        "popularity": _log_ratio(i.popularity_score, i.max_popularity),
        "sales": _log_ratio(i.purchases_30d, i.max_purchases),
        "price_competitiveness": 0.5 if i.price_percentile is None else 1 - i.price_percentile,
        "availability": (0.7 + 0.3 * min(1.0, (i.offer_count - 1) / 2)) if i.in_stock else 0.0,
        "image_quality": {"approved": 1.0, "degraded": 0.5}.get(i.image_quality, 0.0),
        "engagement": min(1.0, engagement_rate / 0.5),
        "freshness": math.exp(-max(0.0, i.age_days) / 90),
        # ML-only (not in FACTORS / rule weights): peers within the product's category.
        "rating_vs_category": 0.5 if i.rating_percentile is None else 1 - i.rating_percentile,
        "review_confidence_vs_category": (
            0.5 if i.review_percentile is None else 1 - i.review_percentile
        ),
    }
    return {k: round(v, 4) for k, v in factors.items()}


def weighted_score(factors: dict[str, float], weights: dict[str, float]) -> tuple[float, dict[str, float]]:
    """Returns (score 0..1, per-factor contribution to the score)."""
    total = sum(w for f, w in weights.items() if f in FACTORS and w > 0)
    if total <= 0:
        return 0.0, {f: 0.0 for f in FACTORS}
    contributions = {
        f: round(weights.get(f, 0) * float(factors.get(f, 0.0)) / total, 4) for f in FACTORS
    }
    return round(sum(contributions.values()), 4), contributions


def validate_weights(weights: dict[str, float]) -> dict[str, float]:
    unknown = set(weights) - set(FACTORS)
    if unknown:
        raise ValueError(f"unknown factors: {sorted(unknown)}; allowed: {list(FACTORS)}")
    if any(w < 0 or w > 100 for w in weights.values()):
        raise ValueError("weights must be between 0 and 100")
    if not any(w > 0 for w in weights.values()):
        raise ValueError("at least one weight must be > 0")
    return {f: float(weights.get(f, 0.0)) for f in FACTORS}
