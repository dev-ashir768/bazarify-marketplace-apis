"""Sends vendor orders to vendor APIs and keeps their status in sync.

submit:  PENDING_SUBMISSION -> SUBMITTED (or FAILED after MAX_ATTEMPTS / a permanent rejection).
         From the 2nd attempt on, the vendor is first asked whether it already has our reference:
         a timed-out request may have succeeded, and a blind retry would create a duplicate.
sync:    SUBMITTED/CONFIRMED/SHIPPED orders are polled; vendor states are applied with history.
         DELIVERED -> COD collected; CANCELLED/RETURNED -> not collected.
Fake-order checks and confirmation calls are the vendor's job. We keep what they tell us: their
status text, a normalized cancel reason, milestone times, and a log of every API call.
The customer-facing order status is always derived from its vendor parts.
"""

import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError, ConflictError, NotFoundError
from app.core.logging import get_logger
from app.modules.catalog.models import ProductOffer
from app.modules.orders.emails import queue_status_change
from app.modules.orders.models import (
    Order,
    OrderStatus,
    OrderStatusEvent,
    PaymentStatus,
    VendorOrder,
)
from app.modules.orders.vendor_log import logged_call, request_payload
from app.modules.providers.adapters.base import ProviderAdapter
from app.modules.providers.models import Provider
from app.modules.providers.order_contract import (
    TERMINAL_STATES,
    CancelReason,
    OrderCustomer,
    OrderLine,
    VendorOrderError,
    VendorOrderRequest,
    VendorOrderResult,
    VendorOrderState,
)
from app.modules.providers.sync_engine import build_adapter

log = get_logger(__name__)

MAX_ATTEMPTS = 5
SYNC_EVERY = timedelta(minutes=5)
ACTIVE_STATES = (VendorOrderState.SUBMITTED, VendorOrderState.CONFIRMED, VendorOrderState.SHIPPED)
SHIPPED_OR_LATER = {VendorOrderState.SHIPPED, VendorOrderState.DELIVERED}


@dataclass(slots=True)
class SubmitOutcome:
    state: VendorOrderState
    retry: bool = False  # transient failure, try again later


def derive_order_status(states: list[VendorOrderState]) -> OrderStatus:
    if any(s == VendorOrderState.FAILED for s in states):
        return OrderStatus.ACTION_REQUIRED
    live = [s for s in states if s not in (VendorOrderState.CANCELLED, VendorOrderState.RETURNED)]
    if not live:
        return OrderStatus.CANCELLED
    if all(s == VendorOrderState.DELIVERED for s in live):
        return OrderStatus.DELIVERED
    if any(s == VendorOrderState.DELIVERED for s in live):
        return OrderStatus.PARTIALLY_DELIVERED
    if all(s in SHIPPED_OR_LATER for s in live):
        return OrderStatus.SHIPPED
    if any(s in SHIPPED_OR_LATER for s in live):
        return OrderStatus.PARTIALLY_SHIPPED
    if all(s in (VendorOrderState.SUBMITTED, VendorOrderState.CONFIRMED) for s in live):
        return OrderStatus.PROCESSING
    return OrderStatus.PLACED


class FulfilmentService:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def _load(
        self, vendor_order_id: uuid.UUID, *, lock: bool = True
    ) -> tuple[VendorOrder, Order, Provider]:
        vo = await self.s.get(VendorOrder, vendor_order_id, with_for_update=lock)
        if vo is None:
            raise NotFoundError("Vendor order not found")
        order = await self.s.get(Order, vo.order_id)
        provider = await self.s.get(Provider, vo.provider_id)
        assert order is not None and provider is not None
        return vo, order, provider

    async def set_state(
        self,
        vo: VendorOrder,
        state: VendorOrderState,
        *,
        source: str,
        note: str | None = None,
        actor_id: uuid.UUID | None = None,
        tracking_number: str | None = None,
        vendor_status: str | None = None,
        cancel_reason: CancelReason | None = None,
        cancel_note: str | None = None,
    ) -> None:
        if tracking_number:
            vo.tracking_number = tracking_number
        if vendor_status:
            vo.vendor_status = vendor_status[:100]
        if state in (VendorOrderState.CANCELLED, VendorOrderState.RETURNED) and (
            cancel_reason or cancel_note
        ):
            vo.cancel_reason = cancel_reason or vo.cancel_reason or CancelReason.OTHER
            vo.cancel_note = (cancel_note or vo.cancel_note or "")[:500] or None
        if vo.state == state:
            return
        now = func.now()
        if state in (VendorOrderState.CONFIRMED, VendorOrderState.SHIPPED, VendorOrderState.DELIVERED):
            vo.confirmed_at = vo.confirmed_at or now
        if state in SHIPPED_OR_LATER:
            vo.shipped_at = vo.shipped_at or now
        if state in TERMINAL_STATES or state == VendorOrderState.FAILED:
            vo.closed_at = now
            if state in (VendorOrderState.CANCELLED, VendorOrderState.RETURNED) and vo.cancel_reason is None:
                vo.cancel_reason = CancelReason.OTHER
        self.s.add(
            OrderStatusEvent(
                order_id=vo.order_id,
                vendor_order_id=vo.id,
                from_state=vo.state.value,
                to_state=state.value,
                source=source,
                actor_id=actor_id,
                note=note,
            )
        )
        vo.state = state
        if state == VendorOrderState.DELIVERED:
            vo.payment_status = PaymentStatus.COD_COLLECTED
        elif state in (VendorOrderState.CANCELLED, VendorOrderState.RETURNED):
            vo.payment_status = PaymentStatus.NOT_COLLECTED
        await self.s.flush()
        await self._refresh_order_status(vo.order_id)

    async def _refresh_order_status(self, order_id: uuid.UUID) -> None:
        order = await self.s.get(Order, order_id, populate_existing=True)
        assert order is not None
        states = list(await self.s.scalars(select(VendorOrder.state).where(VendorOrder.order_id == order_id)))
        new = derive_order_status(states)
        if order.status != new:
            self.s.add(
                OrderStatusEvent(
                    order_id=order_id, from_state=order.status.value, to_state=new.value, source="system"
                )
            )
            order.status = new
            await self.s.flush()  # readers that reload the order must see the new status
            await queue_status_change(self.s, order, new)

    async def _request(self, vo: VendorOrder, order: Order) -> VendorOrderRequest:
        offer_ids = [i.offer_id for i in vo.items if i.offer_id]
        locations: dict[uuid.UUID, list[dict[str, Any]]] = {}
        if offer_ids:
            rows = await self.s.execute(
                select(ProductOffer.id, ProductOffer.locations).where(ProductOffer.id.in_(offer_ids))
            )
            locations = {oid: list(locs or []) for oid, locs in rows}
        return VendorOrderRequest(
            reference=vo.number,
            customer=OrderCustomer(
                name=order.customer_name,
                phone=order.customer_phone,
                email=order.customer_email,
                address_line=order.address_line,
                city=order.city,
                area=order.area,
                postal_code=order.postal_code,
                notes=order.notes,
            ),
            lines=[
                OrderLine(
                    external_product_id=i.external_product_id,
                    external_variant_id=i.external_variant_id,
                    provider_sku=i.provider_sku,
                    title=i.title,
                    quantity=i.quantity,
                    unit_price=i.unit_price,
                    locations=locations.get(i.offer_id, []) if i.offer_id else [],
                )
                for i in vo.items
            ],
            currency=order.currency,
            items_total=vo.items_total,
            delivery_fee=vo.delivery_fee,
            cod_amount=vo.cod_amount,
        )

    async def submit(self, vendor_order_id: uuid.UUID) -> SubmitOutcome:
        vo, order, provider = await self._load(vendor_order_id)
        if vo.state != VendorOrderState.PENDING_SUBMISSION:
            return SubmitOutcome(vo.state)
        adapter: ProviderAdapter = await build_adapter(self.s, provider)
        try:
            if not adapter.can_order():
                vo.last_error = f"adapter '{provider.adapter_key}' can't place orders"
                await self.set_state(vo, VendorOrderState.FAILED, source="system", note=vo.last_error)
                return SubmitOutcome(VendorOrderState.FAILED)
            vo.submit_attempts += 1
            result: VendorOrderResult | None = None
            log_ctx = {"vendor_order_id": vo.id, "provider_id": provider.id}
            try:
                if vo.submit_attempts > 1:  # did an earlier attempt land?
                    result = await logged_call(
                        self.s, **log_ctx, operation="lookup", request={"reference": vo.number},
                        call=lambda: adapter.lookup_order(vo.number),
                    )  # fmt: skip
                if result is None:
                    req = await self._request(vo, order)
                    result = await logged_call(
                        self.s, **log_ctx, operation="place", request=request_payload(req),
                        call=lambda: adapter.place_order(req),
                    )  # fmt: skip
            except VendorOrderError as exc:
                return await self._submit_failed(vo, str(exc), retryable=exc.retryable)
            except Exception as exc:  # network errors etc.: outcome unknown -> retry (with lookup)
                return await self._submit_failed(vo, f"{type(exc).__name__}: {exc}", retryable=True)
            vo.external_order_id = result.external_order_id
            vo.submitted_at = func.now()
            vo.last_error = None
            target = (
                result.state
                if result.state != VendorOrderState.PENDING_SUBMISSION
                else VendorOrderState.SUBMITTED
            )
            await self._apply(vo, result, target)
            log.info("vendor_order_submitted", vendor_order=vo.number, external_id=vo.external_order_id)
            return SubmitOutcome(target)
        finally:
            await adapter.aclose()

    async def _submit_failed(self, vo: VendorOrder, error: str, *, retryable: bool) -> SubmitOutcome:
        vo.last_error = error[:2000]
        if retryable and vo.submit_attempts < MAX_ATTEMPTS:
            log.warning(
                "vendor_order_submit_retry", vendor_order=vo.number, attempt=vo.submit_attempts, error=error
            )
            await self.s.flush()
            return SubmitOutcome(vo.state, retry=True)
        await self.set_state(vo, VendorOrderState.FAILED, source="system", note=vo.last_error[:500])
        log.error("vendor_order_failed", vendor_order=vo.number, attempts=vo.submit_attempts, error=error)
        return SubmitOutcome(VendorOrderState.FAILED)

    async def sync(self, vendor_order_id: uuid.UUID) -> VendorOrderState:
        vo, _, provider = await self._load(vendor_order_id)
        if vo.state not in ACTIVE_STATES or not vo.external_order_id:
            return vo.state
        adapter = await build_adapter(self.s, provider)
        try:
            if not adapter.supports_orders or not adapter.supports_order_status:
                return vo.state  # status is updated manually in the portal
            ext = vo.external_order_id
            result = await logged_call(
                self.s, vendor_order_id=vo.id, provider_id=provider.id, operation="get",
                request={"external_order_id": ext}, call=lambda: adapter.get_order(ext),
            )  # fmt: skip
        except Exception as exc:
            log.warning("vendor_order_sync_failed", vendor_order=vo.number, error=repr(exc)[:300])
            return vo.state
        finally:
            await adapter.aclose()
        vo.last_synced_at = func.now()
        await self._apply(vo, result, result.state)
        return vo.state

    async def _apply(self, vo: VendorOrder, result: VendorOrderResult, state: VendorOrderState) -> None:
        note = None
        if result.vendor_status and result.vendor_status != vo.vendor_status:
            note = f"vendor: {result.vendor_status}"[:500]
        await self.set_state(
            vo,
            state,
            source="vendor",
            note=note,
            tracking_number=result.tracking_number,
            vendor_status=result.vendor_status,
            cancel_reason=result.cancel_reason,
            cancel_note=result.reason_text,
        )

    async def due_for_sync(self, limit: int = 200) -> list[uuid.UUID]:
        rows = await self.s.scalars(
            select(VendorOrder.id)
            .where(
                VendorOrder.state.in_(ACTIVE_STATES),
                VendorOrder.external_order_id.is_not(None),
                or_(
                    VendorOrder.last_synced_at.is_(None), VendorOrder.last_synced_at < func.now() - SYNC_EVERY
                ),
            )
            .order_by(VendorOrder.last_synced_at.asc().nulls_first())
            .limit(limit)
        )
        return list(rows)

    async def stuck_submissions(self) -> list[uuid.UUID]:
        """Pending orders whose task was lost (e.g. worker crash) -> re-dispatch."""
        rows = await self.s.scalars(
            select(VendorOrder.id).where(
                VendorOrder.state == VendorOrderState.PENDING_SUBMISSION,
                VendorOrder.updated_at < func.now() - timedelta(minutes=15),
            )
        )
        return list(rows)

    # --- Admin actions ------------------------------------------------------------------------
    async def admin_retry(self, vendor_order_id: uuid.UUID, admin_id: uuid.UUID) -> VendorOrder:
        vo, _, _ = await self._load(vendor_order_id)
        if vo.state != VendorOrderState.FAILED:
            raise ConflictError("Only failed vendor orders can be retried")
        vo.submit_attempts = 0
        await self.set_state(
            vo,
            VendorOrderState.PENDING_SUBMISSION,
            source="admin",
            actor_id=admin_id,
            note="retry submission",
        )
        return vo

    async def admin_set_state(
        self,
        vendor_order_id: uuid.UUID,
        state: VendorOrderState,
        admin_id: uuid.UUID,
        note: str | None,
        tracking_number: str | None,
        cancel_reason: CancelReason | None = None,
    ) -> VendorOrder:
        """Manual update, e.g. for vendors whose API has no status endpoint."""
        vo, _, _ = await self._load(vendor_order_id)
        if vo.state in TERMINAL_STATES:
            raise ConflictError(f"Vendor order is already {vo.state.value}")
        if state == VendorOrderState.PENDING_SUBMISSION:
            raise AppError("Use retry to resubmit a failed order")
        await self.set_state(
            vo, state, source="admin", actor_id=admin_id, note=note, tracking_number=tracking_number,
            cancel_reason=cancel_reason, cancel_note=note if cancel_reason else None,
        )  # fmt: skip
        return vo

    async def admin_cancel(
        self,
        vendor_order_id: uuid.UUID,
        admin_id: uuid.UUID,
        note: str | None,
        reason: CancelReason = CancelReason.CUSTOMER_REQUEST,
    ) -> VendorOrder:
        vo, _, provider = await self._load(vendor_order_id)
        if vo.state in TERMINAL_STATES:
            raise ConflictError(f"Vendor order is already {vo.state.value}")
        if vo.state == VendorOrderState.SHIPPED:
            raise ConflictError("Already shipped: mark it returned when it comes back instead")
        if vo.external_order_id:
            adapter = await build_adapter(self.s, provider)
            try:
                if adapter.supports_cancel:
                    ext = vo.external_order_id
                    await logged_call(
                        self.s, vendor_order_id=vo.id, provider_id=provider.id, operation="cancel",
                        request={"external_order_id": ext, "reason": reason.value},
                        call=lambda: adapter.cancel_order(ext),
                    )  # fmt: skip
                else:
                    note = f"{note or ''} (vendor API can't cancel: inform the vendor manually)".strip()
            except VendorOrderError as exc:
                raise AppError(f"Vendor refused cancellation: {exc}") from exc
            finally:
                await adapter.aclose()
        await self.set_state(
            vo, VendorOrderState.CANCELLED, source="admin", actor_id=admin_id, note=note,
            cancel_reason=reason, cancel_note=note,
        )  # fmt: skip
        return vo
