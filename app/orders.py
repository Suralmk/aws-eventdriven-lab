"""Orders stored in DynamoDB (`orders` table, partition key `order_id`)."""

import base64
import binascii
import json
from datetime import datetime, timezone
from decimal import Decimal
from enum import StrEnum
from functools import lru_cache
from typing import Any

import boto3
from boto3.dynamodb.conditions import Attr
from botocore.exceptions import BotoCoreError, ClientError

from app.config import Settings, get_settings


class OrderStatus(StrEnum):
    CREATED = "created"
    CANCELLED = "cancelled"


class OrderExists(Exception):
    """An order with this order_id is already stored."""


class OrderNotFound(Exception):
    """No order with this order_id."""


class OrderAlreadyCancelled(Exception):
    """The order was cancelled before."""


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
        session = boto3.session.Session(
            region_name=settings.aws_region,
            aws_access_key_id=settings.aws_access_key_id,
            aws_secret_access_key=settings.aws_secret_access_key,
        )
        self._table = session.resource(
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
        if it is in another status, OrderAlreadyCancelled."""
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
                if "Item" not in exc.response:
                    raise OrderNotFound(order_id) from exc
                raise OrderAlreadyCancelled(order_id) from exc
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
