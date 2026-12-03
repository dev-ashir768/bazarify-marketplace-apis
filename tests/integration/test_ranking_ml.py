"""Learned ranking signal: training on engagement, validation guard, admin blend, engine output."""

import random
import uuid
from typing import Any

import numpy as np
import pytest
from httpx import AsyncClient
from sqlalchemy import delete, update
from sqlalchemy.dialects.postgresql import insert

from app.modules.ranking import ml
from app.modules.ranking.engine import RankingEngine
from app.modules.ranking.models import ProductRanking
from app.modules.system.models import SystemSetting
from app.modules.tracking.models import ProductStats
from tests.integration.test_engagement import _catalog

API = "/api/v1/admin"


def test_fit_logistic_recovers_known_effect() -> None:
    rng = np.random.default_rng(1)
    x = rng.normal(size=(400, 2))
    trials = np.full(400, 200.0)
    p = 1 / (1 + np.exp(-(-2.0 + 1.0 * x[:, 0])))  # only feature 0 matters
    succ = rng.binomial(200, p).astype(float)
    coef, intercept = ml.fit_logistic(x, succ, trials, l2=0.1)
    assert abs(coef[0] - 1.0) < 0.1 and abs(coef[1]) < 0.1 and abs(intercept + 2.0) < 0.1


async def _synthetic_engagement(sm: Any, pids: list[str], *, signal: bool) -> None:
    """Approved images convert 10x better (if signal), with some noise from the other factors."""
    rnd = random.Random(7)
    async with sm() as s:
        await RankingEngine(s).compute([uuid.UUID(p) for p in pids])
        for i, p in enumerate(pids):
            image = float(i % 2)
            factors = {f: round(rnd.random(), 3) for f in ml.FEATURES} | {"image_quality": image}
            rate = (0.2 if image else 0.02) if signal else 0.08
            views = 200
            conversions = sum(rnd.random() < rate for _ in range(views))
            await s.execute(
                update(ProductRanking)
                .where(ProductRanking.product_id == uuid.UUID(p))
                .values(factors=factors)
            )
            row = {
                "product_id": uuid.UUID(p),
                "views_30d": views,
                "carts_30d": conversions,
                "purchases_30d": 0,
            }
            await s.execute(
                insert(ProductStats)
                .values(**row)
                .on_conflict_do_update(index_elements=["product_id"], set_=row)
            )
        await s.commit()


@pytest.fixture
async def clean_ml(sessionmaker: Any) -> Any:
    async with sessionmaker() as s:
        await s.execute(delete(SystemSetting).where(SystemSetting.key == ml.SETTINGS_KEY))
        await s.execute(update(ProductStats).values(views_30d=0))  # only this test's products train
        await s.commit()
    yield
    async with sessionmaker() as s:
        await s.execute(delete(SystemSetting).where(SystemSetting.key == ml.SETTINGS_KEY))
        await s.commit()


async def test_train_activate_blend(
    sessionmaker: Any,
    client: AsyncClient,
    sent_tasks: list[Any],
    clean_ml: None,
    admin_headers: dict[str, str],
) -> None:
    headers = admin_headers
    too_few = (await client.post(f"{API}/ranking/ml/train", headers=headers)).json()
    assert too_few["status"] == "insufficient_data"

    pids = await _catalog(sessionmaker, 9_100, count=80)
    await _synthetic_engagement(sessionmaker, pids, signal=True)
    r = await client.post(f"{API}/ranking/ml/train", headers=headers)
    model = r.json()
    assert model["status"] == "succeeded", model
    assert model["metrics"]["improvement"] > 0.05
    odds = model["odds_ratio_per_std"]
    assert odds["image_quality"] > 2 and max(v for k, v in odds.items() if k != "image_quality") < 1.5

    # Not active until an admin says so; alpha is capped.
    status = (await client.get(f"{API}/ranking/ml", headers=headers)).json()
    assert status["config"]["alpha"] == 0 and status["models"][0]["id"] == model["id"]
    capped = await client.put(
        f"{API}/ranking/ml", json={"model_id": model["id"], "alpha": 0.8}, headers=headers
    )
    assert capped.status_code == 422
    r = await client.put(f"{API}/ranking/ml", json={"model_id": model["id"], "alpha": 0.3}, headers=headers)
    assert r.status_code == 200 and any(n.endswith("recompute_rankings") for n, *_ in sent_tasks)

    async with sessionmaker() as s:
        blend = await ml.active_blend(s)
    assert blend is not None and blend.alpha == 0.3
    base = dict.fromkeys(ml.FEATURES, 0.5)
    good_p = blend.model.predict(base | {"image_quality": 1.0})
    bad_p = blend.model.predict(base | {"image_quality": 0.0})
    assert good_p > 3 * bad_p  # learned: approved images convert ~10x better

    good = uuid.UUID(pids[1])
    async with sessionmaker() as s:
        await RankingEngine(s).compute([good])
        await s.commit()
    async with sessionmaker() as s:
        r = await s.get(ProductRanking, good)
    assert r is not None and 0 <= r.factors["ml_score"] <= 1
    assert r.contributions["ml_model"] == pytest.approx(0.3 * r.factors["ml_score"], abs=1e-3)
    assert r.score == pytest.approx(sum(r.contributions.values()), abs=2e-3)

    # Turn off -> pure rules again.
    await client.put(f"{API}/ranking/ml", json={"model_id": None, "alpha": 0}, headers=headers)
    async with sessionmaker() as s:
        await RankingEngine(s).compute([good])
        await s.commit()
    async with sessionmaker() as s:
        assert "ml_model" not in (await s.get(ProductRanking, good)).contributions  # type: ignore[union-attr]


async def test_model_without_signal_is_rejected(
    sessionmaker: Any, client: AsyncClient, clean_ml: None, admin_headers: dict[str, str]
) -> None:
    headers = admin_headers
    pids = await _catalog(sessionmaker, 9_200, count=80)
    await _synthetic_engagement(sessionmaker, pids, signal=False)  # conversion unrelated to features
    model = (await client.post(f"{API}/ranking/ml/train", headers=headers)).json()
    assert model["status"] == "rejected"
    r = await client.put(f"{API}/ranking/ml", json={"model_id": model["id"], "alpha": 0.2}, headers=headers)
    assert r.status_code == 400
