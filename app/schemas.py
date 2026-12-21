from datetime import datetime, timezone
from decimal import Decimal
from enum import StrEnum
from typing import Any
from uuid import uuid4

from typing import Annotated

from pydantic import AfterValidator, BaseModel, EmailStr, Field

# JSON numbers lose trailing zeros (49.90 -> 49.9); normalise money to 2 places.
Money = Annotated[
    Decimal,
    Field(gt=0, max_digits=12, decimal_places=2),
    AfterValidator(lambda v: v.quantize(Decimal("0.01"))),
]


class EventType(StrEnum):
    ORDER_CREATED = "order.created"
    ORDER_CANCELLED = "order.cancelled"
    PAYMENT_CAPTURED = "payment.captured"


class Event(BaseModel):
    """Envelope every consumer receives. `event_id` is the idempotency key."""

    event_id: str = Field(default_factory=lambda: str(uuid4()))
    event_type: EventType
    version: int = 1
    occurred_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    data: dict[str, Any]


class OrderCreate(BaseModel):
    order_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    customer_email: EmailStr
    total: Money
    currency: str = Field(default="USD", min_length=3, max_length=3)


class OrderCancel(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


class PaymentCreate(BaseModel):
    payment_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    order_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    amount: Money
    currency: str = Field(default="USD", min_length=3, max_length=3)


class Order(BaseModel):
    order_id: str
    customer_email: str
    total: Money
    currency: str
    status: str
    cancel_reason: str | None = None
    payment_id: str | None = None
    created_at: datetime
    updated_at: datetime


class OrderPage(BaseModel):
    items: list[Order]
    next_token: str | None = None


class PublishedEvent(BaseModel):
    event_id: str
    event_type: EventType
    message_id: str
