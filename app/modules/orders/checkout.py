"""COD checkout: quote a cart, then place the order (guest or logged-in).

Offer selection: for each variant, the cheapest active in-stock offer from an active vendor whose
adapter can take orders (or the offer the customer pinned). The cart is split per vendor; each
vendor part gets that vendor's delivery fee and is sent to the vendor's order API separately.

Placement is safe under concurrency and retries:
  - offers are locked (SELECT ... FOR UPDATE) while the order is created -> no overselling
  - Idempotency-Key -> a retried request returns the same order instead of a duplicate
  - expected_total -> if prices changed since the customer saw them, refuse with a fresh quote
"""

import hashlib
import secrets
import uuid
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError, ConflictError
from app.modules.catalog.models import Product, ProductOffer, ProductStatus, ProductVariant
from app.modules.catalog.repository import CatalogRepository
from app.modules.images.schemas import media_url
from app.modules.images.service import product_galleries
from app.modules.orders.models import (
    Order,
    OrderItem,
    OrderStatus,
    OrderStatusEvent,
    PaymentMethod,
    PaymentStatus,
    VendorOrder,
)
from app.modules.orders.schemas import CartItemIn, CustomerIn, QuoteGroup, QuoteLine, QuoteOut, QuoteProblem
from app.modules.pricing.models import InventoryHistory
from app.modules.providers.adapters.registry import get_adapter_class
from app.modules.providers.models import Provider
from app.modules.providers.normalized import StockStatus
from app.modules.providers.order_contract import VendorOrderState
from app.modules.tracking.models import EventType
from app.modules.tracking.service import TrackingService

ORDERABLE_STOCK = (StockStatus.IN_STOCK, StockStatus.UNKNOWN)
_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I: easy to read out on the phone


class QuoteRejectedError(ConflictError):
    """Cart can't be ordered as-is (availability or price changed). Carries a fresh quote."""

    def __init__(self, message: str, quote: QuoteOut) -> None:
        super().__init__(message)
        self.quote = quote


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _order_number() -> str:
    from datetime import UTC, datetime

    return f"BZ-{datetime.now(UTC):%y%m%d}-{''.join(secrets.choice(_ALPHABET) for _ in range(6))}"


@dataclass(slots=True)
class _Pick:
    item: CartItemIn
    offer: ProductOffer
    variant: ProductVariant
    product: Product
    provider: Provider


class CheckoutService:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def _candidates(
        self, items: list[CartItemIn], *, lock: bool
    ) -> tuple[list[_Pick], list[QuoteProblem]]:
        variant_ids = {i.variant_id for i in items}
        q = (
            select(ProductOffer, ProductVariant, Product, Provider)
            .join(ProductVariant, ProductVariant.id == ProductOffer.variant_id)
            .join(Product, Product.id == ProductVariant.product_id)
            .join(Provider, Provider.id == ProductOffer.provider_id)
            .where(
                ProductOffer.variant_id.in_(variant_ids),
                ProductOffer.is_active.is_(True),
                ProductOffer.price.is_not(None),
                Provider.is_active.is_(True),
                Product.status.in_([ProductStatus.ACTIVE, ProductStatus.INACTIVE]),
            )
            .order_by(ProductOffer.price, ProductOffer.id)
        )
        if lock:
            q = q.with_for_update(of=ProductOffer)
        by_variant: dict[uuid.UUID, list[tuple[ProductOffer, ProductVariant, Product, Provider]]] = (
            defaultdict(list)
        )
        for row in await self.s.execute(q):
            by_variant[row[1].id].append((row[0], row[1], row[2], row[3]))

        picks: list[_Pick] = []
        problems: list[QuoteProblem] = []
        for item in items:
            rows = by_variant.get(item.variant_id, [])
            if item.offer_id:
                rows = [r for r in rows if r[0].id == item.offer_id]
            orderable = [r for r in rows if get_adapter_class(r[3].adapter_key).supports_orders]
            in_stock = [r for r in orderable if r[0].stock_status in ORDERABLE_STOCK]
            enough = [
                r for r in in_stock if r[0].stock_quantity is None or r[0].stock_quantity >= item.quantity
            ]
            if enough:
                offer, variant, product, provider = enough[0]  # cheapest
                picks.append(_Pick(item, offer, variant, product, provider))
            elif in_stock:
                problems.append(QuoteProblem(variant_id=item.variant_id, reason="insufficient_stock"))
            elif rows and not orderable:
                problems.append(QuoteProblem(variant_id=item.variant_id, reason="not_orderable"))
            else:
                problems.append(QuoteProblem(variant_id=item.variant_id, reason="unavailable"))
        return picks, problems

    async def _build_quote(self, picks: list[_Pick], problems: list[QuoteProblem]) -> QuoteOut:
        galleries = await product_galleries(self.s, list({p.product.id for p in picks}))
        groups: dict[uuid.UUID, QuoteGroup] = {}
        currencies = {p.offer.currency for p in picks}
        for p in picks:
            assert p.offer.price is not None
            g = groups.get(p.provider.id)
            if g is None:
                g = groups[p.provider.id] = QuoteGroup(
                    provider_id=p.provider.id,
                    vendor_name=p.provider.name,
                    items=[],
                    items_total=Decimal("0"),
                    delivery_fee=p.provider.delivery_fee,
                    total=Decimal("0"),
                )
            gallery = galleries.get(p.product.id) or []
            image = (
                media_url(gallery[0].id, "small")
                if gallery
                else (p.offer.image_urls[0] if p.offer.image_urls else None)
            )
            line_total = p.offer.price * p.item.quantity
            g.items.append(
                QuoteLine(
                    variant_id=p.variant.id,
                    offer_id=p.offer.id,
                    product_id=p.product.id,
                    title=p.product.title,
                    options=p.variant.options or {},
                    image_url=image,
                    unit_price=p.offer.price,
                    quantity=p.item.quantity,
                    line_total=line_total,
                )
            )
            g.items_total += line_total
        for g in groups.values():
            g.total = g.items_total + g.delivery_fee
        items_total = sum((g.items_total for g in groups.values()), Decimal("0"))
        delivery_total = sum((g.delivery_fee for g in groups.values()), Decimal("0"))
        if len(currencies) > 1:
            raise AppError("Items in different currencies can't be ordered together")
        return QuoteOut(
            groups=list(groups.values()),
            items_total=items_total,
            delivery_total=delivery_total,
            grand_total=items_total + delivery_total,
            currency=next(iter(currencies), None),
            problems=problems,
        )

    async def quote(self, items: list[CartItemIn]) -> QuoteOut:
        _merge_duplicates(items)
        picks, problems = await self._candidates(items, lock=False)
        return await self._build_quote(picks, problems)

    async def place(
        self,
        items: list[CartItemIn],
        customer: CustomerIn,
        payment_method: PaymentMethod,
        expected_total: Decimal | None,
        *,
        idempotency_key: str,
        user_id: uuid.UUID | None,
        session_id: str | None,
        ip: str | None,
        user_agent: str | None,
    ) -> tuple[Order, str | None, list[uuid.UUID]]:
        """Returns (order, guest tracking token or None, product ids whose stock changed)."""
        existing = await self.s.scalar(select(Order).where(Order.idempotency_key == idempotency_key))
        if existing is not None:
            return existing, None, []  # replay of a request we already handled

        items = _merge_duplicates(items)
        picks, problems = await self._candidates(items, lock=True)
        quote = await self._build_quote(picks, problems)
        if problems:
            raise QuoteRejectedError("Some items are no longer available as requested", quote)
        if expected_total is not None and expected_total != quote.grand_total:
            raise QuoteRejectedError(
                "Prices changed since you last checked; please review the new total", quote
            )

        token = None if user_id else secrets.token_urlsafe(24)
        order = Order(
            id=uuid.uuid4(),
            number=_order_number(),
            user_id=user_id,
            guest_token_hash=hash_token(token) if token else None,
            idempotency_key=idempotency_key,
            customer_name=customer.name,
            customer_phone=customer.phone,
            customer_email=str(customer.email) if customer.email else None,
            address_line=customer.address_line,
            city=customer.city,
            area=customer.area,
            postal_code=customer.postal_code,
            notes=customer.notes,
            status=OrderStatus.PLACED,
            payment_method=payment_method,
            currency=quote.currency or "PKR",
            items_total=quote.items_total,
            delivery_total=quote.delivery_total,
            grand_total=quote.grand_total,
            ip=ip,
            user_agent=user_agent[:300] if user_agent else None,
        )
        # Insert in dependency order with explicit flushes (status events/items have no ORM
        # relationship to their parents, so the unit of work wouldn't order them for us).
        try:
            async with self.s.begin_nested():
                self.s.add(order)
                await self.s.flush()
        except IntegrityError:
            # Same idempotency key raced in from a parallel request: return that order.
            await self.s.rollback()
            existing = await self.s.scalar(select(Order).where(Order.idempotency_key == idempotency_key))
            if existing is None:
                raise
            return existing, None, []
        picks_by_offer = {p.offer.id: p for p in picks}
        tracking = TrackingService(self.s)
        changed_products: set[uuid.UUID] = set()
        for n, group in enumerate(quote.groups, start=1):
            vo = VendorOrder(
                id=uuid.uuid4(),
                number=f"{order.number}-{n}",
                order_id=order.id,
                provider_id=group.provider_id,
                state=VendorOrderState.PENDING_SUBMISSION,
                payment_status=PaymentStatus.COD_PENDING,
                items_total=group.items_total,
                delivery_fee=group.delivery_fee,
                cod_amount=group.total,
            )
            self.s.add(vo)
            await self.s.flush()
            for line in group.items:
                pick = picks_by_offer[line.offer_id]
                self.s.add(
                    OrderItem(
                        vendor_order_id=vo.id,
                        product_id=line.product_id,
                        variant_id=line.variant_id,
                        offer_id=line.offer_id,
                        external_product_id=pick.offer.external_product_id,
                        external_variant_id=pick.offer.external_variant_id,
                        provider_sku=pick.offer.provider_sku,
                        title=line.title,
                        options=line.options,
                        image_url=line.image_url,
                        unit_price=line.unit_price,
                        quantity=line.quantity,
                        line_total=line.line_total,
                    )
                )
                _reserve_stock(self.s, pick.offer, line.quantity)
                changed_products.add(line.product_id)
                await tracking.record(
                    EventType.PURCHASE,
                    line.product_id,
                    user_id,
                    session_id,
                    context={"order": order.number, "quantity": line.quantity},
                )
            self.s.add(
                OrderStatusEvent(
                    order_id=order.id,
                    vendor_order_id=vo.id,
                    from_state=None,
                    to_state=VendorOrderState.PENDING_SUBMISSION.value,
                    source="customer",
                )
            )
        await self.s.flush()
        await self.s.refresh(order, ["vendor_orders"])
        await CatalogRepository(self.s).refresh_aggregates(changed_products)
        return order, token, list(changed_products)


def _merge_duplicates(items: list[CartItemIn]) -> list[CartItemIn]:
    """Same variant (and pinned offer) twice in the cart -> one line with the summed quantity."""
    merged: dict[tuple[uuid.UUID, uuid.UUID | None], CartItemIn] = {}
    for i in items:
        key = (i.variant_id, i.offer_id)
        if key in merged:
            merged[key] = merged[key].model_copy(
                update={"quantity": min(20, merged[key].quantity + i.quantity)}
            )
        else:
            merged[key] = i
    items[:] = list(merged.values())
    return items


def _reserve_stock(session: AsyncSession, offer: ProductOffer, quantity: int) -> None:
    """Optimistically take stock locally so the next buyer sees it before the next vendor sync."""
    if offer.stock_quantity is None:
        return
    offer.stock_quantity = max(0, offer.stock_quantity - quantity)
    if offer.stock_quantity == 0:
        offer.stock_status = StockStatus.OUT_OF_STOCK
    session.add(
        InventoryHistory(
            offer_id=offer.id, stock_quantity=offer.stock_quantity, stock_status=offer.stock_status
        )
    )
