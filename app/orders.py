"""Orders stored in DynamoDB (`orders` table, partition key `order_id`)."""

import base64
import binascii
import json
from datetime import datetime, timezone
from decimal import Decimal
from enum import StrEnum
from functools import lru_cache
from typing import Any

from boto3.dynamodb.conditions import Attr
from botocore.exceptions import BotoCoreError, ClientError

from app.config import Settings, aws_session, get_settings


class OrderStatus(StrEnum):
    CREATED = "created"
    CANCELLED = "cancelled"
    PAID = "paid"


class OrderExists(Exception):
    """An order with this order_id is already stored."""


class OrderNotFound(Exception):
    """No order with this order_id."""


class OrderStatusConflict(Exception):
    """The order is not in the status the change requires."""

    def __init__(self, order_id: str, current: str):
        super().__init__(f"Order {order_id} is {current}")
        self.order_id = order_id
        self.current = current


class InvalidPageToken(Exception):
    """next_token is not one this API handed out."""


class StoreError(Exception):
    """DynamoDB could not be reached or rejected the call."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_conditional_failure(exc: ClientError) -> bool:
    return exc.response["Error"]["Code"] == "ConditionalCheckFailedException"


class OrderStore:
    def __init__(self, settings: Settings):
        self._table = aws_session(settings).resource(
            "dynamodb", endpoint_url=settings.aws_endpoint_url
        ).Table(settings.orders_table)

    def create(self, order: dict[str, Any]) -> dict[str, Any]:
        """Save a new order with status `created`. Raises OrderExists on a
        repeated order_id, so a resend never overwrites the original."""
        now = _now()
        item = {
            **order,
            "total": Decimal(str(order["total"])),
            "status": OrderStatus.CREATED.value,
            "created_at": now,
            "updated_at": now,
        }
        try:
            self._table.put_item(Item=item, ConditionExpression=Attr("order_id").not_exists())
        except ClientError as exc:
            if _is_conditional_failure(exc):
                raise OrderExists(order["order_id"]) from exc
            raise StoreError(str(exc)) from exc
        except BotoCoreError as exc:
            raise StoreError(str(exc)) from exc
        return item

    def delete(self, order_id: str) -> None:
        """Undo a create whose event could not be published."""
        try:
            self._table.delete_item(Key={"order_id": order_id})
        except (BotoCoreError, ClientError) as exc:
            raise StoreError(str(exc)) from exc

    def set_status(
        self,
        order_id: str,
        status: OrderStatus,
        *,
        expected: OrderStatus,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Move an order from `expected` to `status`. Raises OrderNotFound or,
        if it is in another status, OrderStatusConflict."""
        try:
            response = self._table.update_item(
                Key={"order_id": order_id},
                UpdateExpression="SET #s = :s, updated_at = :t, cancel_reason = :r",
                ConditionExpression=Attr("order_id").exists() & Attr("status").eq(expected.value),
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={":s": status.value, ":t": _now(), ":r": reason},
                ReturnValues="ALL_NEW",
                ReturnValuesOnConditionCheckFailure="ALL_OLD",
            )
        except ClientError as exc:
            if _is_conditional_failure(exc):
                raise _condition_error(order_id, exc) from exc
            raise StoreError(str(exc)) from exc
        except BotoCoreError as exc:
            raise StoreError(str(exc)) from exc
        return response["Attributes"]

    def mark_paid(self, order_id: str, payment_id: str) -> dict[str, Any]:
        """Move a `created` order to `paid`. Repeating it with the same
        payment_id is a no-op, so a redelivered payment message is safe."""
        try:
            response = self._table.update_item(
                Key={"order_id": order_id},
                UpdateExpression="SET #s = :paid, payment_id = :p, updated_at = :t",
                ConditionExpression=Attr("order_id").exists()
                & (
                    Attr("status").eq(OrderStatus.CREATED.value)
                    | (Attr("status").eq(OrderStatus.PAID.value) & Attr("payment_id").eq(payment_id))
                ),
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={":paid": OrderStatus.PAID.value, ":p": payment_id, ":t": _now()},
                ReturnValues="ALL_NEW",
                ReturnValuesOnConditionCheckFailure="ALL_OLD",
            )
        except ClientError as exc:
            if _is_conditional_failure(exc):
                raise _condition_error(order_id, exc) from exc
            raise StoreError(str(exc)) from exc
        except BotoCoreError as exc:
            raise StoreError(str(exc)) from exc
        return response["Attributes"]

    def get(self, order_id: str) -> dict[str, Any]:
        try:
            item = self._table.get_item(Key={"order_id": order_id}).get("Item")
        except (BotoCoreError, ClientError) as exc:
            raise StoreError(str(exc)) from exc
        if item is None:
            raise OrderNotFound(order_id)
        return item

    def list(self, limit: int, next_token: str | None = None) -> tuple[list[dict[str, Any]], str | None]:
        """One page of orders, in no particular order (a Scan). Fine at lab
        size; add a GSI and Query if orders must be listed by date or customer."""
        params: dict[str, Any] = {"Limit": limit}
        if next_token:
            params["ExclusiveStartKey"] = _decode_token(next_token)
        try:
            response = self._table.scan(**params)
        except (BotoCoreError, ClientError) as exc:
            raise StoreError(str(exc)) from exc
        last_key = response.get("LastEvaluatedKey")
        return response.get("Items", []), _encode_token(last_key) if last_key else None


def _condition_error(order_id: str, exc: ClientError) -> Exception:
    """Turn a failed update condition into OrderNotFound or OrderStatusConflict."""
    item = exc.response.get("Item")
    if item is None:
        return OrderNotFound(order_id)
    current = item["status"]["S"]
    if current == OrderStatus.PAID.value and "payment_id" in item:
        current = f"paid by {item['payment_id']['S']}"
    return OrderStatusConflict(order_id, current)


def _encode_token(key: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(key).encode()).decode()


def _decode_token(token: str) -> dict[str, Any]:
    try:
        key = json.loads(base64.urlsafe_b64decode(token.encode()))
    except (binascii.Error, ValueError) as exc:
        raise InvalidPageToken(token) from exc
    if not isinstance(key, dict) or set(key) != {"order_id"} or not isinstance(key["order_id"], str):
        raise InvalidPageToken(token)
    return key


@lru_cache
def get_order_store() -> OrderStore:
    return OrderStore(get_settings())
