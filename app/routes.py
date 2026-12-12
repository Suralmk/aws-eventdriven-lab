from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import JSONResponse

from app.config import APP_NAME, APP_VERSION, get_settings
from app.publisher import EventPublisher, PublishError, get_publisher
from app.schemas import (
    Event,
    EventType,
    OrderCancel,
    OrderCreate,
    PaymentCreate,
    PublishedEvent,
)

router = APIRouter()

# Handlers are plain `def` on purpose: boto3 is blocking, and FastAPI runs
# sync handlers in its threadpool so they don't stall the event loop.


def _publish(publisher: EventPublisher, event: Event) -> PublishedEvent:
    try:
        message_id = publisher.publish(event)
    except PublishError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Event bus unavailable") from exc
    return PublishedEvent(event_id=event.event_id, event_type=event.event_type, message_id=message_id)


@router.post("/orders", status_code=status.HTTP_202_ACCEPTED, response_model=PublishedEvent, tags=["orders"])
def create_order(order: OrderCreate, publisher: EventPublisher = Depends(get_publisher)):
    event = Event(event_type=EventType.ORDER_CREATED, data=order.model_dump(mode="json"))
    return _publish(publisher, event)


@router.post(
    "/orders/{order_id}/cancel",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=PublishedEvent,
    tags=["orders"],
)
def cancel_order(
    order_id: str,
    body: OrderCancel | None = None,
    publisher: EventPublisher = Depends(get_publisher),
):
    data = {"order_id": order_id, "reason": body.reason if body else None}
    event = Event(event_type=EventType.ORDER_CANCELLED, data=data)
    return _publish(publisher, event)


@router.post("/payments", status_code=status.HTTP_202_ACCEPTED, response_model=PublishedEvent, tags=["payments"])
def create_payment(payment: PaymentCreate, publisher: EventPublisher = Depends(get_publisher)):
    event = Event(event_type=EventType.PAYMENT_CAPTURED, data=payment.model_dump(mode="json"))
    try:
        message_id = publisher.publish_payment(
            event, group_id=payment.order_id, dedup_id=payment.payment_id
        )
    except PublishError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Payments queue unavailable") from exc
    return PublishedEvent(event_id=event.event_id, event_type=event.event_type, message_id=message_id)


@router.get("/health", tags=["health"])
def health():
    """Liveness: the process is up. Does not touch AWS."""
    return {"status": "healthy", "name": APP_NAME, "version": APP_VERSION, "env": get_settings().app_env}


@router.get("/ready", tags=["health"])
@router.get("/health/ready", tags=["health"], include_in_schema=False)
def ready(publisher: EventPublisher = Depends(get_publisher)):
    """Readiness: SNS topic and FIFO queue are reachable. Returns 503 if not,
    so a load balancer or orchestrator holds traffic until AWS is reachable."""
    checks = publisher.check()
    healthy = all(value == "ok" for value in checks.values())
    return JSONResponse(
        status_code=status.HTTP_200_OK if healthy else status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"status": "ready" if healthy else "not_ready", "checks": checks},
    )
