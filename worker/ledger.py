"""Idempotency ledger in the `processed-events` table.

SQS delivers at least once, so the same event can arrive twice. Each
consumer records the events it finished, keyed by (event_id, consumer).
"""

import time

from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError

# Entries expire after a week; enable TTL on `expires_at` so DynamoDB
# deletes them. SQS never redelivers anything that old.
RETENTION_SECONDS = 7 * 24 * 3600


class ProcessedEvents:
    def __init__(self, table):
        self._table = table

    def seen(self, event_id: str, consumer: str) -> bool:
        response = self._table.get_item(
            Key={"event_id": event_id, "consumer": consumer},
            ConsistentRead=True,
        )
        return "Item" in response

    def record(self, event_id: str, consumer: str) -> None:
        """Written after the handler succeeds, never before: a record for a
        failed attempt would make SQS's retry skip the event."""
        try:
            self._table.put_item(
                Item={
                    "event_id": event_id,
                    "consumer": consumer,
                    "processed_at": int(time.time()),
                    "expires_at": int(time.time()) + RETENTION_SECONDS,
                },
                ConditionExpression=Attr("event_id").not_exists(),
            )
        except ClientError as exc:
            # Another worker finished the same event first: nothing to do.
            if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
