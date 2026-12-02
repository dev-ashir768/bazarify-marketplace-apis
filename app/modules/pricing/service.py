"""Applies provider price/stock to an offer and records history only when values change."""

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.catalog.models import ProductOffer
from app.modules.pricing.models import InventoryHistory, PriceHistory
from app.modules.providers.normalized import NormalizedVariant, StockStatus


def apply_offer_state(
    session: AsyncSession, offer: ProductOffer, v: NormalizedVariant, now: datetime, *, is_new: bool
) -> tuple[bool, bool]:
    """Returns (price_changed, stock_changed). New offers always get an initial history row."""
    status = v.stock_status or StockStatus.UNKNOWN
    price_changed = is_new or (offer.price, offer.compare_at_price, offer.currency) != (
        v.price,
        v.compare_at_price,
        v.currency,
    )
    stock_changed = is_new or (offer.stock_quantity, offer.stock_status) != (v.stock_quantity, status)

    if price_changed:
        offer.price, offer.compare_at_price, offer.currency = v.price, v.compare_at_price, v.currency
        offer.price_updated_at = now
    if stock_changed:
        offer.stock_quantity, offer.stock_status = v.stock_quantity, status
        offer.inventory_updated_at = now
    return price_changed, stock_changed


def record_history(session: AsyncSession, offer: ProductOffer, *, price: bool, stock: bool) -> None:
    """Call after the offer has an id (flushed)."""
    if price:
        session.add(
            PriceHistory(
                offer_id=offer.id,
                price=offer.price,
                compare_at_price=offer.compare_at_price,
                currency=offer.currency,
            )
        )
    if stock:
        session.add(
            InventoryHistory(
                offer_id=offer.id, stock_quantity=offer.stock_quantity, stock_status=offer.stock_status
            )
        )


def deactivate_offer(session: AsyncSession, offer: ProductOffer, now: datetime) -> bool:
    """Provider no longer lists this product. Returns True if anything changed."""
    if not offer.is_active and offer.stock_status == StockStatus.DISCONTINUED:
        return False
    offer.is_active = False
    offer.stock_status = StockStatus.DISCONTINUED
    offer.inventory_updated_at = now
    record_history(session, offer, price=False, stock=True)
    return True
