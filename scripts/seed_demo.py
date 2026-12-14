"""Optional local demo data: mock vendors with products, and orders in every state.

    make seed-demo                                # 3 demo vendors + ~40 orders + match candidates
    PYTHONPATH=. uv run python scripts/seed_demo.py --matches-only   # or --activity-only

For admin + menus only, use `make seed` (scripts/seed.py). Never run against production.
Uses the `mock` adapter (fake products, fake vendor order API).
"""

import asyncio
import random
import secrets
import sys
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import select

import app.models  # noqa: F401
from app.core.config import get_settings
from app.core.db import worker_sessionmaker
from app.modules.catalog.models import ProductOffer
from app.modules.catalog.normalizer import Normalizer
from app.modules.orders.checkout import CheckoutService
from app.modules.orders.fulfilment import FulfilmentService
from app.modules.orders.models import PaymentMethod, VendorOrder
from app.modules.orders.schemas import CartItemIn, CustomerIn
from app.modules.providers.models import SyncTrigger, SyncType
from app.modules.providers.repository import ProviderRepository
from app.modules.providers.schemas import ProviderCreate
from app.modules.providers.service import ProviderService
from app.modules.providers.sync_engine import SyncEngine
from app.workers.celery_app import celery_app

VENDORS = [  # name, delivery fee, mock order behaviour
    ("Demo Electronics Hub", "150", "accept"),
    ("Demo Fashion House", "200", "refuse_delivery"),
    ("Demo Perfume Co", "120", "reject_fake"),
]
NAMES = ["Ayesha Khan", "Bilal Ahmed", "Sana Iqbal", "Usman Tariq", "Hina Raza", "Omar Farooq", "Zara Malik"]
CITIES = ["Karachi", "Lahore", "Islamabad", "Rawalpindi", "Faisalabad"]


async def seed_matches(sm: Any) -> None:
    """Two vendors listing the same products with slightly different titles/SKUs -> match review."""
    seed = 950_000 + secrets.randbelow(5_000) * 10
    for name, cfg in (
        ("Demo Twin Mart", {}),
        ("Demo Twin Outlet", {"sku_prefix": "OTHER", "title_suffix": " Plus"}),
    ):
        tag = secrets.token_hex(3)
        async with sm() as s:
            svc = ProviderService(ProviderRepository(s))
            p = await svc.create(
                ProviderCreate(code=f"demo_{tag}", name=name, adapter_key="mock", delivery_fee=Decimal("100"))
            )
            await svc.set_credentials(
                p.id,
                {
                    "product_count": 4,
                    "catalog_seed": seed,
                    "id_prefix": f"T{tag}",
                    "include_barcodes": False,
                    **cfg,
                },
            )
            job = await svc.start_job(p.id, SyncType.FULL, SyncTrigger.MANUAL)
            await s.commit()
        await SyncEngine(sm).run(job.id)
        stats = await Normalizer(sm).run(p.id)
        print(f"vendor: {name} (review candidates: {stats.review_candidates})")


REVIEW_TEXTS = [
    (5, "Excellent quality", "Exactly as pictured, arrived in two days. Would buy again."),
    (4, "Good value", "Works well for the price. Packaging could be better."),
    (2, "Not as described", "Colour is different from the photos and it feels cheap."),
    (5, None, "Bohat acha product hai, delivery bhi time pe hui."),
    (1, "Spam?", "Visit my shop for cheaper prices!!! call 0300-0000000"),
    (3, "Okay", "Average. Does the job."),
]
QUERIES = [
    "wireless earbuds",
    "smart watch",
    "perfume",
    "heels",
    "power bank",
    "ladies bag",
    "oud",
    "xyzzy gadget",
]


async def seed_activity(sm: Any, rnd: random.Random) -> None:
    """Reviews (pending/approved/reported), 30 days of browsing events and searches, then rollups."""
    from datetime import UTC, datetime, timedelta

    from app.modules.analytics.rollup import rollup_daily
    from app.modules.catalog.models import Product, ProductStatus
    from app.modules.ranking.engine import RankingEngine
    from app.modules.reviews.models import (
        ReportReason,
        ReportStatus,
        Review,
        ReviewReport,
        ReviewSource,
        ReviewStatus,
    )
    from app.modules.reviews.service import ReviewService
    from app.modules.tracking.models import EventSource, EventType, ProductEvent, SearchEvent
    from app.modules.tracking.stats import refresh_product_stats
    from app.modules.users.models import User

    async with sm() as s:
        pids = list(
            await s.scalars(
                select(Product.id)
                .where(Product.status == ProductStatus.ACTIVE)
                .order_by(Product.id)
                .limit(60)
            )
        )
        user = await s.scalar(select(User).limit(1))
        if not pids or user is None:
            print("activity: no products/users, skipped")
            return
        now = datetime.now(UTC)
        touched = set()
        for i in range(18):
            rating, title, body = rnd.choice(REVIEW_TEXTS)
            pid = rnd.choice(pids[:15])
            status = ReviewStatus.PENDING if i % 3 == 0 else ReviewStatus.APPROVED
            r = Review(
                id=uuid.uuid4(), product_id=pid, user_id=None, rating=rating, title=title, body=body,
                status=status, source=ReviewSource.MARKETPLACE, verified_purchase=i % 2 == 0,
                helpful_count=rnd.randint(0, 9),
                unhelpful_count=rnd.randint(0, 3), open_report_count=0,
            )  # fmt: skip
            s.add(r)
            if status == ReviewStatus.APPROVED and rating <= 2:
                await s.flush()
                s.add(
                    ReviewReport(
                        id=uuid.uuid4(),
                        review_id=r.id,
                        user_id=user.id,
                        status=ReportStatus.OPEN,
                        reason=ReportReason.SPAM if title == "Spam?" else ReportReason.OFF_TOPIC,
                        comment="Looks like an advert" if title == "Spam?" else None,
                    )
                )
                r.open_report_count = 1
            touched.add(pid)
        await s.flush()
        for pid in touched:
            await ReviewService(s).refresh_aggregate(pid)

        events = []
        for d in range(30):
            day = now - timedelta(days=d)
            for _ in range(rnd.randint(40, 90)):
                pid = rnd.choice(pids)
                who = f"demo-{rnd.randint(1, 300)}"
                at = day - timedelta(minutes=rnd.randint(0, 1400))
                src = rnd.choice(
                    [EventSource.SEARCH, EventSource.CATEGORY, EventSource.HOME, EventSource.RECOMMENDATION]
                )
                events.append(
                    ProductEvent(
                        event_type=EventType.VIEW,
                        product_id=pid,
                        session_id=who,
                        source=src,
                        created_at=at,
                        context={},
                    )
                )
                if rnd.random() < 0.35:
                    ctx = (
                        {"rec_kind": rnd.choice(["related", "trending", "personal"])}
                        if src == EventSource.RECOMMENDATION
                        else {}
                    )
                    events.append(
                        ProductEvent(
                            event_type=EventType.CLICK,
                            product_id=pid,
                            session_id=who,
                            source=src,
                            created_at=at,
                            context=ctx,
                        )
                    )
                if rnd.random() < 0.12:
                    events.append(
                        ProductEvent(
                            event_type=EventType.ADD_TO_CART,
                            product_id=pid,
                            session_id=who,
                            source=src,
                            created_at=at + timedelta(minutes=2),
                            context={},
                        )
                    )
                if rnd.random() < 0.05:
                    events.append(
                        ProductEvent(
                            event_type=EventType.WISHLIST_ADD,
                            product_id=pid,
                            session_id=who,
                            source=src,
                            created_at=at,
                            context={},
                        )
                    )
            for _ in range(rnd.randint(10, 25)):
                q = rnd.choice(QUERIES)
                s.add(
                    SearchEvent(
                        id=uuid.uuid4(),
                        query=q,
                        normalized_query=q,
                        filters={},
                        results_count=0 if q.startswith("xyzzy") else rnd.randint(3, 40),
                        session_id=f"demo-{rnd.randint(1, 300)}",
                        created_at=day - timedelta(minutes=rnd.randint(0, 1400)),
                    )
                )
        s.add_all(events)
        await s.commit()
    async with sm() as s:
        await rollup_daily(s, 31)
        await refresh_product_stats(s)
        await RankingEngine(s).recompute_all()
        await s.commit()
    print(f"activity: 18 reviews, {len(events)} events, searches, rollups and rankings")


async def main() -> None:
    if get_settings().is_production:
        raise SystemExit("Refusing to seed demo data in production")
    celery_app.send_task = lambda *a, **k: None  # type: ignore[method-assign]  # no worker needed
    rnd = random.Random(7)  # noqa: S311 - demo data, not security
    sm, engine = worker_sessionmaker()
    providers: list[tuple[uuid.UUID, str]] = []
    if "--activity-only" in sys.argv:
        try:
            await seed_activity(sm, rnd)
        finally:
            await engine.dispose()
        return
    if "--matches-only" in sys.argv:
        try:
            await seed_matches(sm)
        finally:
            await engine.dispose()
        return
    try:
        for i, (name, fee, mode) in enumerate(VENDORS):
            tag = secrets.token_hex(3)
            async with sm() as s:
                svc = ProviderService(ProviderRepository(s))
                p = await svc.create(
                    ProviderCreate(
                        code=f"demo_{tag}", name=name, adapter_key="mock", delivery_fee=Decimal(fee)
                    )
                )
                await svc.set_credentials(
                    p.id,
                    {"product_count": 12, "catalog_seed": 900_000 + i * 50 + rnd.randint(0, 40_000) * 100,
                     "id_prefix": f"D{tag}", "order_mode": mode},
                )  # fmt: skip
                job = await svc.start_job(p.id, SyncType.FULL, SyncTrigger.MANUAL)
                await s.commit()
            await SyncEngine(sm).run(job.id)
            await Normalizer(sm).run(p.id)
            providers.append((p.id, mode))
            print(f"vendor: {name} ({mode})")

        placed = 0
        for n in range(40):
            pid, _ = rnd.choice(providers)
            async with sm() as s:
                offers = list(
                    await s.scalars(
                        select(ProductOffer).where(
                            ProductOffer.provider_id == pid,
                            ProductOffer.is_active,
                            ProductOffer.stock_quantity > 3,
                        )
                    )
                )
                if not offers:
                    continue
                o = rnd.choice(offers)
                name = rnd.choice(NAMES)
                customer = CustomerIn(
                    name=name,
                    phone="0300" + str(rnd.randint(1_000_000, 1_000_020)),  # repeats -> customer history
                    email=f"{name.split()[0].lower()}{n}@example.com",
                    address_line=f"House {rnd.randint(1, 300)}, Street {rnd.randint(1, 40)}",
                    city=rnd.choice(CITIES),
                )
                order, _, _ = await CheckoutService(s).place(
                    [CartItemIn(variant_id=o.variant_id, quantity=rnd.randint(1, 2))],
                    customer,
                    PaymentMethod.COD,
                    None,
                    idempotency_key=uuid.uuid4().hex,
                    user_id=None,
                    session_id=None,
                    ip="127.0.0.1",
                    user_agent="seed",
                )
                await s.commit()
                vids = list(await s.scalars(select(VendorOrder.id).where(VendorOrder.order_id == order.id)))
            # Leave some orders untouched; push others through submit + 1..4 status syncs.
            steps = rnd.choice([0, 1, 2, 3, 4, 4])
            async with sm() as s:
                svc2 = FulfilmentService(s)
                for vid in vids:
                    if steps:
                        await svc2.submit(vid)
                    for _ in range(max(0, steps - 1)):
                        await svc2.sync(vid)
                await s.commit()
            placed += 1
        print(f"orders placed: {placed}")
        await seed_matches(sm)
        await seed_activity(sm, rnd)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
