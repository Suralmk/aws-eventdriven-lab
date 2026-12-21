"""The receive → dedupe → handle → delete loop for one SQS queue."""

import json
import logging
import threading
from collections.abc import Callable

from botocore.exceptions import BotoCoreError, ClientError
from pydantic import ValidationError

from app.schemas import Event
from worker.ledger import ProcessedEvents

logger = logging.getLogger(__name__)

Handler = Callable[[Event], None]

WAIT_SECONDS = 20  # long polling: one cheap request per 20 s when idle
RETRY_PAUSE_SECONDS = 5  # after SQS itself errors


def parse_event(body: str) -> Event:
    """Raw message delivery gives the event JSON as-is. Without it, SNS wraps
    the event in a notification envelope; unwrap that too."""
    payload = json.loads(body)
    if payload.get("Type") == "Notification" and "Message" in payload:
        payload = json.loads(payload["Message"])
    return Event.model_validate(payload)


class QueueConsumer:
    """Polls one queue until `stop` is set.

    A message is deleted only after its handler succeeds. On any failure it
    is left alone: SQS shows it again after the visibility timeout and moves
    it to the queue's DLQ after maxReceiveCount attempts.
    """

    def __init__(
        self,
        sqs,
        queue_name: str,
        handler: Handler,
        ledger: ProcessedEvents,
        stop: threading.Event,
    ):
        self.queue_name = queue_name
        self._sqs = sqs
        self._handler = handler
        self._ledger = ledger
        self._stop = stop
        self._queue_url: str | None = None

    def run(self) -> None:
        logger.info("Consuming %s", self.queue_name)
        while not self._stop.is_set():
            try:
                self.poll_once()
            except (BotoCoreError, ClientError):
                logger.exception("Polling %s failed; retrying in %ss", self.queue_name, RETRY_PAUSE_SECONDS)
                self._stop.wait(RETRY_PAUSE_SECONDS)
        logger.info("Stopped %s", self.queue_name)

    def poll_once(self, wait_seconds: int = WAIT_SECONDS) -> int:
        """Receive one batch and process it. Returns how many were handled."""
        response = self._sqs.receive_message(
            QueueUrl=self.queue_url,
            MaxNumberOfMessages=10,
            WaitTimeSeconds=wait_seconds,
            MessageSystemAttributeNames=["MessageGroupId", "ApproximateReceiveCount"],
        )
        handled = 0
        # FIFO: once a message fails, skip the rest of its group in this
        # batch so a later payment is never applied before an earlier one.
        failed_groups: set[str] = set()
        for message in response.get("Messages", []):
            group = message.get("Attributes", {}).get("MessageGroupId")
            if group in failed_groups:
                continue
            if self._process(message):
                self._sqs.delete_message(QueueUrl=self.queue_url, ReceiptHandle=message["ReceiptHandle"])
                handled += 1
            elif group:
                failed_groups.add(group)
        return handled

    @property
    def queue_url(self) -> str:
        if self._queue_url is None:
            self._queue_url = self._sqs.get_queue_url(QueueName=self.queue_name)["QueueUrl"]
        return self._queue_url

    def _process(self, message: dict) -> bool:
        """True if the message is done and can be deleted."""
        attempt = message.get("Attributes", {}).get("ApproximateReceiveCount", "?")
        try:
            event = parse_event(message["Body"])
        except (ValueError, ValidationError):
            # Retrying won't fix it; it ends up in the DLQ for a person to look at.
            logger.error("%s: unreadable message %s (attempt %s)", self.queue_name, message["MessageId"], attempt)
            return False

        log_ctx = (self.queue_name, event.event_type, event.event_id)
        if self._ledger.seen(event.event_id, self.queue_name):
            logger.info("%s: skip duplicate %s event_id=%s", *log_ctx)
            return True

        try:
            self._handler(event)
        except Exception:
            logger.exception("%s: %s event_id=%s failed (attempt %s)", *log_ctx, attempt)
            return False

        try:
            self._ledger.record(event.event_id, self.queue_name)
        except (BotoCoreError, ClientError):
            # The work is done, so the message is still deleted. Worst case a
            # duplicate delivery runs the (idempotent) handler once more.
            logger.exception("%s: could not record event_id=%s", self.queue_name, event.event_id)
        logger.info("%s: handled %s event_id=%s", *log_ctx)
        return True
