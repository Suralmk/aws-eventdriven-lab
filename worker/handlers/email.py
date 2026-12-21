"""email-queue: order confirmation through SES."""

import logging

from app.schemas import Event, EventType

logger = logging.getLogger(__name__)


class OrderEmailHandler:
    def __init__(self, ses, sender: str | None):
        self._ses = ses
        self._sender = sender

    def __call__(self, event: Event) -> None:
        if event.event_type != EventType.ORDER_CREATED:
            logger.warning("email: ignoring %s (check the subscription filter)", event.event_type)
            return

        order = event.data
        subject = f"Order {order['order_id']} received"
        body = f"Thanks for your order {order['order_id']}. Total: {order['total']} {order['currency']}."

        if not self._sender:
            logger.info("email: SES_SENDER_EMAIL not set, would send %r to %s", subject, order["customer_email"])
            return

        self._ses.send_email(
            FromEmailAddress=self._sender,
            Destination={"ToAddresses": [order["customer_email"]]},
            Content={
                "Simple": {
                    "Subject": {"Data": subject},
                    "Body": {"Text": {"Data": body}},
                }
            },
        )
        logger.info("email: sent %r to %s", subject, order["customer_email"])
