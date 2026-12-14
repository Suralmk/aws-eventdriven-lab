from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import JSONResponse

from app.auth import require_api_key
from app.config import APP_NAME, APP_VERSION, get_settings
from app.orders import (
    InvalidPageToken,
    OrderAlreadyCancelled,
    OrderExists,
    OrderNotFound,
    OrderStatus,
    OrderStore,
    StoreError,
    get_order_store,
)
from app.publisher import EventPublisher, PublishError, get_publisher
from app.schemas import (
    Event,
    EventType,
    Order,
    OrderCancel,
    OrderCreate,
    OrderPage,
    PaymentCreate,
    PublishedEvent,
)

router = APIRouter()

# Business endpoints need X-API-Key; /health and /ready stay open for the ALB.
PROTECTED = [Depends(require_api_key)]

# Handlers are plain `def` on purpose: boto3 is blocking, and FastAPI runs
# sync handlers in its threadpool so they don't stall the event loop.


def _publish(publisher: EventPublisher, event: Event) -> PublishedEvent:
    try:
        message_id = publisher.publish(event)
    except PublishError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Event bus unavailable") from exc
    return PublishedEvent(event_id=event.event_id, event_type=event.event_type, message_id=message_id)


def _store_unavailable(exc: StoreError) -> HTTPException:
    return HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Order store unavailable")


# The order is saved first and the event published second. If publishing
# fails, the save is undone, so the client gets 503 and can simply retry:
# no order exists without its event, and no event goes out for an order
# that was not saved.


@router.post("/orders", status_code=status.HTTP_202_ACCEPTED, response_model=PublishedEvent, tags=["orders"], dependencies=PROTECTED)
def create_order(
    order: OrderCreate,
    publisher: EventPublisher = Depends(get_publisher),
    store: OrderStore = Depends(get_order_store),
):
    data = order.model_dump(mode="json")
    try:
        store.create(data)
    except OrderExists as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, f"Order {order.order_id} already exists") from exc
    except StoreError as exc:
        raise _store_unavailable(exc) from exc

    event = Event(event_type=EventType.ORDER_CREATED, data={**data, "status": OrderStatus.CREATED.value})
    try:
        return _publish(publisher, event)
    except HTTPException:
        store.delete(order.order_id)
        raise


@router.post(
    "/orders/{order_id}/cancel",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=PublishedEvent,
    tags=["orders"],
    dependencies=PROTECTED,
)
def cancel_order(
    order_id: str,
    body: OrderCancel | None = None,
    publisher: EventPublisher = Depends(get_publisher),
    store: OrderStore = Depends(get_order_store),
):
    reason = body.reason if body else None
    try:
        store.set_status(order_id, OrderStatus.CANCELLED, expected=OrderStatus.CREATED, reason=reason)
    except OrderNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Order {order_id} not found") from exc
    except OrderAlreadyCancelled as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, f"Order {order_id} is already cancelled") from exc
    except StoreError as exc:
        raise _store_unavailable(exc) from exc

    data = {"order_id": order_id, "reason": reason, "status": OrderStatus.CANCELLED.value}
    event = Event(event_type=EventType.ORDER_CANCELLED, data=data)
    try:
        return _publish(publisher, event)
    except HTTPException:
        store.set_status(order_id, OrderStatus.CREATED, expected=OrderStatus.CANCELLED)
        raise


@router.get("/orders", response_model=OrderPage, tags=["orders"], dependencies=PROTECTED)
def list_orders(
    limit: int = Query(20, ge=1, le=100),
    next_token: str | None = Query(None, description="`next_token` from the previous page"),
    store: OrderStore = Depends(get_order_store),
):
    try:
        items, token = store.list(limit, next_token)
    except InvalidPageToken as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid next_token") from exc
    except StoreError as exc:
        raise _store_unavailable(exc) from exc
    return OrderPage(items=items, next_token=token)


@router.get("/orders/{order_id}", response_model=Order, tags=["orders"], dependencies=PROTECTED)
def get_order(order_id: str, store: OrderStore = Depends(get_order_store)):
    try:
        return store.get(order_id)
    except OrderNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Order {order_id} not found") from exc
    except StoreError as exc:
        raise _store_unavailable(exc) from exc


@router.post("/payments", status_code=status.HTTP_202_ACCEPTED, response_model=PublishedEvent, tags=["payments"], dependencies=PROTECTED)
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
