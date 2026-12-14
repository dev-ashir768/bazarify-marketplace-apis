import uuid
from typing import Any

from pydantic import BaseModel, Field, field_validator

from app.modules.tracking.models import EventSource, EventType

# Client-reported events. Purchases and reviews stay server-side only.
CLIENT_EVENT_TYPES = {
    EventType.VIEW,
    EventType.CLICK,
    EventType.ADD_TO_CART,
    EventType.REMOVE_FROM_CART,
    EventType.WISHLIST_ADD,
    EventType.WISHLIST_REMOVE,
}


class EventIn(BaseModel):
    event_type: EventType
    product_id: uuid.UUID
    source: EventSource | None = None
    context: dict[str, Any] = Field(default_factory=dict)

    @field_validator("event_type")
    @classmethod
    def _client_allowed(cls, v: EventType) -> EventType:
        if v not in CLIENT_EVENT_TYPES:
            raise ValueError(f"'{v.value}' events are recorded by the server")
        return v

    @field_validator("context")
    @classmethod
    def _small_context(cls, v: dict[str, Any]) -> dict[str, Any]:
        if len(v) > 10 or len(str(v)) > 1000:
            raise ValueError("context too large")
        return v


class EventBatchIn(BaseModel):
    events: list[EventIn] = Field(min_length=1, max_length=50)


class EventBatchOut(BaseModel):
    accepted: int
    dropped: int
