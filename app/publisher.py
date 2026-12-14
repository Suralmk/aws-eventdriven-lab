"""Publishes events to SNS (fan-out) and to the payments FIFO queue."""

import logging
from functools import lru_cache

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from app.config import Settings, get_settings

from app.schemas import Event

logger = logging.getLogger(__name__)


class PublishError(Exception):
    """The event could not be handed to AWS."""


class EventPublisher:
    def __init__(self, settings: Settings):
        self._settings = settings
        # Credentials from .env are passed explicitly: pydantic-settings reads
        # .env but does not export it, so boto3 would not otherwise see them.
        session = boto3.session.Session(
            region_name=settings.aws_region,
            aws_access_key_id=settings.aws_access_key_id,
            aws_secret_access_key=settings.aws_secret_access_key,
        )
        self._sns = session.client("sns", endpoint_url=settings.aws_endpoint_url)
        self._sqs = session.client("sqs", endpoint_url=settings.aws_endpoint_url)
        self._payments_queue_url: str | None = None

    def publish(self, event: Event) -> str:
        """Publish to the SNS topic. `event_type` is a message attribute so
        each SQS subscription's filter policy can pick the events it wants."""
        params = {
            "TopicArn": self._settings.sns_topic_arn,
            "Message": event.model_dump_json(),
            "MessageAttributes": {
                "event_type": {"DataType": "String", "StringValue": event.event_type.value},
                "event_id": {"DataType": "String", "StringValue": event.event_id},
            },
        }
        # FIFO topics require a group: one order's events stay in order.
        # event_id as dedup id means a retried publish of the same event is dropped.
        if self._settings.sns_topic_arn.endswith(".fifo"):
            params["MessageGroupId"] = event.data["order_id"]
            params["MessageDeduplicationId"] = event.event_id
        try:
            response = self._sns.publish(**params)
        except (BotoCoreError, ClientError) as exc:
            logger.exception("SNS publish failed for event %s", event.event_id)
            raise PublishError(str(exc)) from exc

        logger.info("Published %s event_id=%s", event.event_type, event.event_id)
        return response["MessageId"]

    def publish_payment(self, event: Event, group_id: str, dedup_id: str) -> str:
        """Send straight to payments.fifo. MessageGroupId keeps one order's
        payments in order; MessageDeduplicationId drops resends within 5 min."""
        try:
            response = self._sqs.send_message(
                QueueUrl=self._get_payments_queue_url(),
                MessageBody=event.model_dump_json(),
                MessageGroupId=group_id,
                MessageDeduplicationId=dedup_id,
                MessageAttributes={
                    "event_type": {"DataType": "String", "StringValue": event.event_type.value},
                },
            )
        except (BotoCoreError, ClientError) as exc:
            logger.exception("FIFO send failed for event %s", event.event_id)
            raise PublishError(str(exc)) from exc

        logger.info("Queued %s event_id=%s group=%s", event.event_type, event.event_id, group_id)
        return response["MessageId"]

    def check(self) -> dict[str, str]:
        """Readiness: confirm the topic and FIFO queue exist and are reachable."""
        status = {}
        try:
            self._sns.get_topic_attributes(TopicArn=self._settings.sns_topic_arn)
            status["sns"] = "ok"
        except (BotoCoreError, ClientError) as exc:
            status["sns"] = f"error: {exc}"

        try:
            self._get_payments_queue_url()
            status["sqs_payments_fifo"] = "ok"
        except (BotoCoreError, ClientError) as exc:
            status["sqs_payments_fifo"] = f"error: {exc}"
            
        return status

    def _get_payments_queue_url(self) -> str:
        if self._payments_queue_url is None:
            response = self._sqs.get_queue_url(QueueName=self._settings.payments_fifo_queue_name)
            self._payments_queue_url = response["QueueUrl"]
        return self._payments_queue_url


@lru_cache
def get_publisher() -> EventPublisher:
    return EventPublisher(get_settings())
