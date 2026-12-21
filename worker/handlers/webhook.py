"""webhook-queue: POST each event to WEBHOOK_TARGET_URL, signed.

The receiver checks `X-Signature` = "sha256=" + HMAC-SHA256(secret, raw body)
and uses `X-Event-Id` to drop duplicates, since a retry resends the event.
"""

import hashlib
import hmac
import logging

import httpx

from app.schemas import Event

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 5  # keep well under the queue's 30 s visibility timeout


def sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


class WebhookHandler:
    def __init__(self, url: str | None, secret: str | None, client: httpx.Client | None = None):
        if url and not secret:
            raise ValueError("WEBHOOK_TARGET_URL is set but WEBHOOK_SIGNING_SECRET is not")
        self._url = url
        self._secret = secret
        self._client = client or httpx.Client(timeout=TIMEOUT_SECONDS)

    def __call__(self, event: Event) -> None:
        if not self._url:
            logger.info("webhook: WEBHOOK_TARGET_URL not set, would deliver event_id=%s", event.event_id)
            return

        body = event.model_dump_json().encode()
        response = self._client.post(
            self._url,
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-Event-Id": event.event_id,
                "X-Event-Type": event.event_type.value,
                "X-Signature": sign(self._secret, body),
            },
        )
        # Any non-2xx raises, so SQS retries and finally dead-letters it.
        response.raise_for_status()
        logger.info("webhook: delivered event_id=%s status=%s", event.event_id, response.status_code)
