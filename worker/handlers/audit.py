"""audit-queue: an append-only audit trail.

Each event becomes one JSON log line on the `audit` logger. In AWS it lands
in CloudWatch Logs (/eventdriven/api), where Logs Insights can query it:
    filter logger = "audit" | fields order_id, event_type, occurred_at
"""

import json
import logging

from app.schemas import Event

audit_log = logging.getLogger("audit")


def record_audit(event: Event) -> None:
    audit_log.info(
        json.dumps(
            {
                "logger": "audit",
                "event_id": event.event_id,
                "event_type": event.event_type.value,
                "occurred_at": event.occurred_at.isoformat(),
                "order_id": event.data.get("order_id"),
                "status": event.data.get("status"),
            }
        )
    )
