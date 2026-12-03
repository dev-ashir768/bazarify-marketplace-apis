"""Records every call to a vendor's order API (vendor_order_api_logs).

The order itself (in `orders`) already holds the customer's details, so the log doesn't need
them: names, phones, emails and addresses are masked in both directions. What stays: amounts,
items, references, vendor ids/status texts, errors and timings, which is what disputes and
debugging need.
"""

import dataclasses
import enum
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.orders.models import VendorOrderApiLog
from app.modules.providers.order_contract import VendorOrderError, VendorOrderRequest, VendorOrderResult

_PII_KEYS = re.compile(
    r"(name|phone|mobile|msisdn|email|address|street|city|area|postal|zip|notes|cnic|token|password|secret)",
    re.I,
)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
_PHONE = re.compile(r"\+?\d[\d\s-]{7,}\d")
MAX_STR = 2000


def _mask(value: Any) -> Any:
    if value is None or value == "":
        return value
    s = str(value)
    digits = re.sub(r"\D", "", s)
    if len(digits) >= 7 and len(digits) >= len(s) - 4:  # looks like a phone number
        return f"***{digits[-3:]}"
    return "***"


def redact(value: Any, key: str = "") -> Any:
    """JSON-safe copy with personal data masked (by key name, and emails/phones inside text)."""
    if key and _PII_KEYS.search(key) and not isinstance(value, dict | list):
        return _mask(value)
    if isinstance(value, dict):
        return {str(k): redact(v, str(k)) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [redact(v, key) for v in value]
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, str):
        value = _PHONE.sub(lambda m: f"***{re.sub(r'\D', '', m.group())[-3:]}", _EMAIL.sub("***@***", value))
        return value[:MAX_STR]
    if isinstance(value, int | float | bool):
        return value
    return str(value)[:MAX_STR]


def request_payload(req: VendorOrderRequest) -> dict[str, Any]:
    return dict(redact(dataclasses.asdict(req)))


def result_payload(res: VendorOrderResult | None) -> dict[str, Any] | None:
    if res is None:
        return {"found": False}
    data = dataclasses.asdict(res)
    return dict(redact(data))


async def logged_call[T](
    session: AsyncSession,
    *,
    vendor_order_id: uuid.UUID,
    provider_id: uuid.UUID,
    operation: str,
    request: dict[str, Any] | None,
    call: Callable[[], Awaitable[T]],
) -> T:
    """Run one vendor API call and record it, success or failure (the exception is re-raised)."""
    started = time.perf_counter()
    entry = VendorOrderApiLog(
        vendor_order_id=vendor_order_id, provider_id=provider_id, operation=operation, request=request
    )
    try:
        result = await call()
    except Exception as exc:
        entry.success = False
        entry.error = redact(f"{type(exc).__name__}: {exc}")
        if isinstance(exc, VendorOrderError):
            entry.response = {"retryable": exc.retryable}
        raise
    else:
        entry.success = True
        entry.response = (
            result_payload(result) if result is None or isinstance(result, VendorOrderResult) else None
        )
        return result
    finally:
        entry.duration_ms = int((time.perf_counter() - started) * 1000)
        session.add(entry)
