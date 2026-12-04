"""Local demo data: mock vendors with products, and orders in every state.

    uv run python scripts/seed_demo.py            # adds 3 demo vendors + ~40 orders
Never run against production. Uses the `mock` adapter (fake products, fake vendor order API).
"""

import asyncio
import random
import secrets
import uuid
from decimal import Decimal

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


async def main() -> None:
    if get_settings().is_production:
        raise SystemExit("Refusing to seed demo data in production")
    celery_app.send_task = lambda *a, **k: None  # type: ignore[method-assign]  # no worker needed
    rnd = random.Random(7)  # noqa: S311 - demo data, not security
    sm, engine = worker_sessionmaker()
    providers: list[tuple[uuid.UUID, str]] = []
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
                     "id_prefix": f"D{tag}", "order_mode": mode, "store_count": 2},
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
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
