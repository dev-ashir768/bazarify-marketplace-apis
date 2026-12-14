"""Learned ranking signal: predicts view -> cart/purchase conversion from product quality factors.

Model    : weighted logistic regression (numpy, Newton/IRLS with L2), one row per product.
Features : only factors that do NOT come from engagement (category-relative rating/reviews,
           price, availability, image, freshness). Training on popularity/sales would just
           teach "popular is popular".
Target   : successes = carts + purchases (30 d), trials = views (30 d).
Guards   : - not trained without enough data (products with views, conversions),
           - a model must beat the constant-rate baseline on a held-out 20% (log-loss) to be
             usable at all,
           - it only *blends* into the rule score: final = (1 - alpha) * rules + alpha * ml,
             alpha is set by an admin (default 0 = off, max 0.5), so rules always dominate.
Each training run is a `model_versions` row (kind "ranking_ml") holding coefficients + metrics.
"""

import hashlib
import math
import uuid
from dataclasses import dataclass
from typing import Any

import numpy as np
from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError, NotFoundError
from app.core.logging import get_logger
from app.modules.ranking.models import ModelVersion
from app.modules.system.models import SystemSetting

log = get_logger(__name__)

KIND = "ranking_ml"
VERSION = "logreg-v2"
SETTINGS_KEY = "ranking_ml"
FEATURES = (
    "rating_vs_category",
    "review_confidence_vs_category",
    "price_competitiveness",
    "availability",
    "image_quality",
    "freshness",
)
MAX_ALPHA = 0.5
MIN_VIEWS = 20  # a product needs this many views to be a training row
MIN_PRODUCTS = 50
MIN_CONVERSIONS = 30
L2 = 1.0

TRAINING_SQL = text(
    """
    SELECT r.product_id, r.factors, s.views_30d,
           least(s.views_30d, s.carts_30d + s.purchases_30d) AS conversions
    FROM product_rankings r JOIN product_stats s ON s.product_id = r.product_id
    WHERE s.views_30d >= :min_views
    """
)


@dataclass(frozen=True, slots=True)
class Model:
    id: uuid.UUID
    coef: np.ndarray
    intercept: float
    mean: np.ndarray
    std: np.ndarray
    p_ref: float  # 95th percentile prediction on training data -> ml score 1.0

    @classmethod
    def from_row(cls, row: ModelVersion) -> "Model":
        p = row.params
        return cls(
            row.id,
            np.array(p["coef"]),
            float(p["intercept"]),
            np.array(p["mean"]),
            np.array(p["std"]),
            float(p["p_ref"]),
        )

    def predict(self, factors: dict[str, float]) -> float:
        x = (np.array([float(factors.get(f, 0.0)) for f in FEATURES]) - self.mean) / self.std
        return float(_sigmoid(x @ self.coef + self.intercept))

    def score(self, p: float) -> float:
        """Prediction mapped to 0..1 so it blends with rule scores."""
        return round(min(1.0, p / self.p_ref), 4) if self.p_ref > 0 else 0.0


@dataclass(frozen=True, slots=True)
class Blend:
    model: Model
    alpha: float


def _sigmoid(z: Any) -> Any:
    return 1 / (1 + np.exp(-np.clip(z, -30, 30)))


def fit_logistic(
    x: np.ndarray, succ: np.ndarray, trials: np.ndarray, l2: float = L2, iters: int = 50
) -> tuple[np.ndarray, float]:
    """Binomial logistic regression by Newton's method (intercept not penalized)."""
    xb = np.hstack([np.ones((len(x), 1)), x])
    w = np.zeros(xb.shape[1])
    base = succ.sum() / trials.sum()
    w[0] = math.log(base / (1 - base))
    penalty = np.eye(len(w)) * l2
    penalty[0, 0] = 0
    for _ in range(iters):
        p = _sigmoid(xb @ w)
        grad = xb.T @ (succ - trials * p) - penalty @ w
        hess = (xb * (trials * p * (1 - p))[:, None]).T @ xb + penalty
        step = np.linalg.solve(hess, grad)
        w += step
        if np.abs(step).max() < 1e-8:
            break
    return w[1:], float(w[0])


def log_loss(p: np.ndarray, succ: np.ndarray, trials: np.ndarray) -> float:
    p = np.clip(p, 1e-9, 1 - 1e-9)
    return float(-(succ * np.log(p) + (trials - succ) * np.log(1 - p)).sum() / trials.sum())


def _holdout(pid: uuid.UUID) -> bool:
    """Stable 20% validation split (same product always on the same side)."""
    return hashlib.sha256(pid.bytes).digest()[0] < 52


async def train(session: AsyncSession) -> ModelVersion:
    """Train on current factors + 30-day engagement; records the run (succeeded/rejected/...)."""
    rows = (await session.execute(TRAINING_SQL, {"min_views": MIN_VIEWS})).all()
    run = ModelVersion(kind=KIND, version=VERSION, params={}, rows=len(rows), status="running")
    session.add(run)
    conversions = sum(int(r.conversions) for r in rows)
    if len(rows) < MIN_PRODUCTS or conversions < MIN_CONVERSIONS:
        run.status = "insufficient_data"
        run.error = (
            f"need >= {MIN_PRODUCTS} products with >= {MIN_VIEWS} views and >= {MIN_CONVERSIONS} "
            f"conversions; have {len(rows)} products, {conversions} conversions"
        )
        run.finished_at = func.now()
        await session.flush()
        return run

    x = np.array([[float(r.factors.get(f, 0.0)) for f in FEATURES] for r in rows])
    succ = np.array([float(r.conversions) for r in rows])
    trials = np.array([float(r.views_30d) for r in rows])
    val = np.array([_holdout(r.product_id) for r in rows])
    if val.all() or not val.any():
        val[: max(1, len(rows) // 5)] = True
        val[max(1, len(rows) // 5) :] = False
    mean, std = x[~val].mean(axis=0), x[~val].std(axis=0)
    std[std < 1e-6] = 1.0  # constant feature: leave unscaled (its coefficient goes to ~0)
    xs = (x - mean) / std

    coef, intercept = fit_logistic(xs[~val], succ[~val], trials[~val])
    p_val = _sigmoid(xs[val] @ coef + intercept)
    base_rate = succ[~val].sum() / trials[~val].sum()
    model_ll = log_loss(p_val, succ[val], trials[val])
    base_ll = log_loss(np.full(val.sum(), base_rate), succ[val], trials[val])
    improvement = (base_ll - model_ll) / base_ll if base_ll > 0 else 0.0
    p_train = _sigmoid(xs[~val] @ coef + intercept)

    run.params = {
        "features": list(FEATURES),
        "coef": [round(float(c), 6) for c in coef],
        "intercept": round(intercept, 6),
        "mean": [float(m) for m in mean],
        "std": [float(s) for s in std],
        "p_ref": float(np.percentile(p_train, 95)),
        # Effect of +1 std of each feature on the odds of converting (readable by admins).
        "odds_ratio_per_std": {f: round(math.exp(c), 3) for f, c in zip(FEATURES, coef, strict=True)},
        "metrics": {
            "train_products": int((~val).sum()),
            "validation_products": int(val.sum()),
            "conversions": conversions,
            "base_rate": round(float(base_rate), 5),
            "validation_log_loss": round(model_ll, 6),
            "baseline_log_loss": round(base_ll, 6),
            "improvement": round(improvement, 4),
        },
    }
    run.status = "succeeded" if improvement > 0 else "rejected"
    if run.status == "rejected":
        run.error = "no better than the constant baseline on held-out products"
    run.finished_at = func.now()
    await session.flush()
    log.info("ranking_ml_trained", status=run.status, products=len(rows), improvement=round(improvement, 4))
    return run


async def get_config(session: AsyncSession) -> dict[str, Any]:
    row = await session.get(SystemSetting, SETTINGS_KEY)
    return {"model_id": None, "alpha": 0.0, "auto_update": False, **(row.value if row else {})}


async def set_config(
    session: AsyncSession, model_id: uuid.UUID | None, alpha: float, auto_update: bool
) -> dict[str, Any]:
    if not 0 <= alpha <= MAX_ALPHA:
        raise AppError(f"alpha must be between 0 and {MAX_ALPHA}")
    if model_id is not None:
        run = await session.get(ModelVersion, model_id)
        if run is None or run.kind != KIND:
            raise NotFoundError("Model not found")
        if run.status != "succeeded":
            raise AppError(f"Model status is '{run.status}'; only succeeded models can be used")
    elif alpha > 0:
        raise AppError("Choose a model to blend (or set alpha to 0)")
    value = {"model_id": str(model_id) if model_id else None, "alpha": alpha, "auto_update": auto_update}
    stmt = insert(SystemSetting).values(key=SETTINGS_KEY, value=value)
    await session.execute(stmt.on_conflict_do_update(index_elements=["key"], set_={"value": value}))
    return value


async def promote_if_auto(session: AsyncSession, run: ModelVersion) -> bool:
    """Scheduled retrain: swap in the new model only if the admin enabled auto_update."""
    cfg = await get_config(session)
    if run.status != "succeeded" or not cfg["auto_update"] or not cfg["model_id"]:
        return False
    await set_config(session, run.id, float(cfg["alpha"]), True)
    return True


async def active_blend(session: AsyncSession) -> Blend | None:
    cfg = await get_config(session)
    if not cfg["model_id"] or float(cfg["alpha"]) <= 0:
        return None
    run = await session.get(ModelVersion, uuid.UUID(cfg["model_id"]))
    if run is None or run.status != "succeeded":
        return None
    return Blend(Model.from_row(run), float(cfg["alpha"]))


async def list_models(session: AsyncSession, limit: int = 10) -> list[dict[str, Any]]:
    rows = await session.scalars(
        select(ModelVersion)
        .where(ModelVersion.kind == KIND)
        .order_by(ModelVersion.started_at.desc())
        .limit(limit)
    )
    return [
        {
            "id": r.id,
            "version": r.version,
            "status": r.status,
            "error": r.error,
            "rows": r.rows,
            "metrics": r.params.get("metrics"),
            "odds_ratio_per_std": r.params.get("odds_ratio_per_std"),
            "started_at": r.started_at,
            "finished_at": r.finished_at,
        }
        for r in rows
    ]
