"""payments.fifo: mark the order as paid.

FIFO with MessageGroupId = order_id delivers one order's payments in order.
A payment for an unknown or cancelled order raises, so after the retries it
lands in payments-dlq.fifo and the alarm tells a person to look at it.
"""

import logging

from app.orders import OrderStore
from app.schemas import Event, EventType

logger = logging.getLogger(__name__)


class PaymentHandler:
    def __init__(self, store: OrderStore):
        self._store = store

    def __call__(self, event: Event) -> None:
        if event.event_type != EventType.PAYMENT_CAPTURED:
            logger.warning("payments: ignoring %s", event.event_type)
            return
        payment = event.data
        self._store.mark_paid(payment["order_id"], payment["payment_id"])
        logger.info("payments: order %s paid by %s", payment["order_id"], payment["payment_id"])
