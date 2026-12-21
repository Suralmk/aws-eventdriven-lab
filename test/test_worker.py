import json
import threading

import boto3
import httpx
import pytest
from moto import mock_aws

from app.config import get_settings
from app.orders import OrderNotFound, OrderStatusConflict, OrderStore
from app.schemas import Event, EventType
from worker.consumer import QueueConsumer, parse_event
from worker.handlers.audit import record_audit
from worker.handlers.email import OrderEmailHandler
from worker.handlers.payments import PaymentHandler
from worker.handlers.webhook import WebhookHandler, sign
from worker.ledger import ProcessedEvents

REGION = "us-east-1"


@pytest.fixture
def env(monkeypatch):
    for key, value in {
        "AWS_REGION": REGION,
        "AWS_DEFAULT_REGION": REGION,
        "AWS_ACCESS_KEY_ID": "test",
        "AWS_SECRET_ACCESS_KEY": "test",
        "AWS_ENDPOINT_URL": "",
        "APP_ENV": "test",
        "LOG_LEVEL": "INFO",
        "SNS_TOPIC_ARN": "arn:aws:sns:us-east-1:123456789012:order-events",
        "PAYMENTS_FIFO_QUEUE_NAME": "payments.fifo",
        "ORDERS_TABLE": "orders",
        "PROCESSED_EVENTS_TABLE": "processed-events",
        "APP_SECRET_ID": "",
    }.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    with mock_aws():
        ddb = boto3.client("dynamodb", region_name=REGION)
        ddb.create_table(
            TableName="orders",
            KeySchema=[{"AttributeName": "order_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "order_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        ddb.create_table(
            TableName="processed-events",
            KeySchema=[
                {"AttributeName": "event_id", "KeyType": "HASH"},
                {"AttributeName": "consumer", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "event_id", "AttributeType": "S"},
                {"AttributeName": "consumer", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        yield get_settings()
    get_settings.cache_clear()


@pytest.fixture
def sqs(env):
    return boto3.client("sqs", region_name=REGION)


@pytest.fixture
def ledger(env):
    return ProcessedEvents(boto3.resource("dynamodb", region_name=REGION).Table("processed-events"))


@pytest.fixture
def store(env):
    return OrderStore(env)


def _order_event(order_id="ord-1", event_type=EventType.ORDER_CREATED) -> Event:
    return Event(
        event_type=event_type,
        data={"order_id": order_id, "customer_email": "buyer@example.com", "total": "19.99", "currency": "USD", "status": "created"},
    )


def _payment_event(order_id="ord-1", payment_id="pay-1") -> Event:
    return Event(
        event_type=EventType.PAYMENT_CAPTURED,
        data={"payment_id": payment_id, "order_id": order_id, "amount": "19.99", "currency": "USD"},
    )


def _consumer(sqs, ledger, handler, queue="audit-queue", fifo=False):
    attrs = {"FifoQueue": "true", "VisibilityTimeout": "0"} if fifo else {"VisibilityTimeout": "0"}
    url = sqs.create_queue(QueueName=queue, Attributes=attrs)["QueueUrl"]
    return QueueConsumer(sqs, queue, handler, ledger, threading.Event()), url


def _depth(sqs, url) -> int:
    attrs = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["ApproximateNumberOfMessages"])
    return int(attrs["Attributes"]["ApproximateNumberOfMessages"])


class Recorder:
    def __init__(self, fail_times=0):
        self.events: list[Event] = []
        self._fail_times = fail_times

    def __call__(self, event: Event) -> None:
        if self._fail_times:
            self._fail_times -= 1
            raise RuntimeError("boom")
        self.events.append(event)


# ---------- consumer loop ----------


def test_message_handled_once_and_deleted(sqs, ledger):
    handler = Recorder()
    consumer, url = _consumer(sqs, ledger, handler)
    event = _order_event()
    sqs.send_message(QueueUrl=url, MessageBody=event.model_dump_json())

    assert consumer.poll_once(wait_seconds=0) == 1
    assert [e.event_id for e in handler.events] == [event.event_id]
    assert _depth(sqs, url) == 0
    assert ledger.seen(event.event_id, "audit-queue")


def test_duplicate_delivery_is_skipped(sqs, ledger):
    handler = Recorder()
    consumer, url = _consumer(sqs, ledger, handler)
    body = _order_event().model_dump_json()
    sqs.send_message(QueueUrl=url, MessageBody=body)
    sqs.send_message(QueueUrl=url, MessageBody=body)

    consumer.poll_once(wait_seconds=0)
    consumer.poll_once(wait_seconds=0)

    assert len(handler.events) == 1
    assert _depth(sqs, url) == 0


def test_same_event_on_two_queues_is_handled_by_each(sqs, ledger):
    """The ledger key is (event_id, consumer), so fan-out still works."""
    event = _order_event()
    email, audit = Recorder(), Recorder()
    email_consumer, email_url = _consumer(sqs, ledger, email, queue="email-queue")
    audit_consumer, audit_url = _consumer(sqs, ledger, audit, queue="audit-queue")
    for url in (email_url, audit_url):
        sqs.send_message(QueueUrl=url, MessageBody=event.model_dump_json())

    email_consumer.poll_once(wait_seconds=0)
    audit_consumer.poll_once(wait_seconds=0)

    assert len(email.events) == len(audit.events) == 1


def test_failing_handler_leaves_message_for_retry(sqs, ledger):
    handler = Recorder(fail_times=1)
    consumer, url = _consumer(sqs, ledger, handler)
    event = _order_event()
    sqs.send_message(QueueUrl=url, MessageBody=event.model_dump_json())

    assert consumer.poll_once(wait_seconds=0) == 0
    assert _depth(sqs, url) == 1
    assert not ledger.seen(event.event_id, "audit-queue")

    # Next delivery succeeds.
    assert consumer.poll_once(wait_seconds=0) == 1
    assert len(handler.events) == 1


def test_unreadable_message_is_left_for_the_dlq(sqs, ledger):
    handler = Recorder()
    consumer, url = _consumer(sqs, ledger, handler)
    sqs.send_message(QueueUrl=url, MessageBody="not json")

    assert consumer.poll_once(wait_seconds=0) == 0
    assert _depth(sqs, url) == 1
    assert handler.events == []


def test_fifo_failure_holds_back_rest_of_group(sqs, ledger):
    handler = Recorder(fail_times=1)
    consumer, url = _consumer(sqs, ledger, handler, queue="payments.fifo", fifo=True)
    first, second = _payment_event(payment_id="pay-1"), _payment_event(payment_id="pay-2")
    for event in (first, second):
        sqs.send_message(QueueUrl=url, MessageBody=event.model_dump_json(), MessageGroupId="ord-1", MessageDeduplicationId=event.event_id)

    deleted = []
    real_delete = sqs.delete_message
    sqs.delete_message = lambda **kw: (deleted.append(kw), real_delete(**kw))

    assert consumer.poll_once(wait_seconds=0) == 0
    # pay-1 failed, so pay-2 was neither applied nor deleted: both get redelivered.
    assert handler.events == []
    assert deleted == []


def test_parse_event_unwraps_sns_envelope():
    event = _order_event()
    envelope = json.dumps({"Type": "Notification", "Message": event.model_dump_json()})
    assert parse_event(envelope).event_id == event.event_id


# ---------- handlers ----------


def test_payment_marks_order_paid(store):
    store.create({"order_id": "ord-1", "customer_email": "a@example.com", "total": "19.99", "currency": "USD"})
    handler = PaymentHandler(store)

    handler(_payment_event())
    handler(_payment_event())  # redelivery is a no-op

    order = store.get("ord-1")
    assert order["status"] == "paid"
    assert order["payment_id"] == "pay-1"


def test_second_payment_for_paid_order_fails(store):
    store.create({"order_id": "ord-1", "customer_email": "a@example.com", "total": "19.99", "currency": "USD"})
    handler = PaymentHandler(store)
    handler(_payment_event(payment_id="pay-1"))

    with pytest.raises(OrderStatusConflict, match="paid by pay-1"):
        handler(_payment_event(payment_id="pay-2"))


def test_payment_for_unknown_order_fails(store):
    with pytest.raises(OrderNotFound):
        PaymentHandler(store)(_payment_event(order_id="nope"))


def test_payment_for_cancelled_order_fails(store):
    from app.orders import OrderStatus

    store.create({"order_id": "ord-1", "customer_email": "a@example.com", "total": "19.99", "currency": "USD"})
    store.set_status("ord-1", OrderStatus.CANCELLED, expected=OrderStatus.CREATED)
    with pytest.raises(OrderStatusConflict, match="cancelled"):
        PaymentHandler(store)(_payment_event())


def test_email_sent_through_ses(env):
    ses = boto3.client("sesv2", region_name=REGION)
    ses.create_email_identity(EmailIdentity="orders@example.com")
    OrderEmailHandler(ses, "orders@example.com")(_order_event())

    sent = boto3.client("ses", region_name=REGION).get_send_quota()["SentLast24Hours"]
    assert sent == 1


def test_email_without_sender_only_logs(caplog):
    caplog.set_level("INFO")
    OrderEmailHandler(ses=None, sender=None)(_order_event())
    assert "would send" in caplog.text


def test_audit_writes_json_line(caplog):
    caplog.set_level("INFO", logger="audit")
    event = _order_event(event_type=EventType.ORDER_CANCELLED)
    record_audit(event)
    line = json.loads(caplog.records[-1].getMessage())
    assert line["event_id"] == event.event_id
    assert line["event_type"] == "order.cancelled"
    assert line["order_id"] == "ord-1"


def test_webhook_is_signed():
    received = []

    def endpoint(request: httpx.Request) -> httpx.Response:
        received.append(request)
        return httpx.Response(200)

    client = httpx.Client(transport=httpx.MockTransport(endpoint))
    event = _order_event()
    WebhookHandler("https://hooks.example.com/orders", "s3cret", client)(event)

    [request] = received
    assert request.headers["X-Event-Id"] == event.event_id
    assert request.headers["X-Signature"] == sign("s3cret", request.content)
    assert json.loads(request.content)["event_id"] == event.event_id


def test_webhook_error_status_raises_for_retry():
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    with pytest.raises(httpx.HTTPStatusError):
        WebhookHandler("https://hooks.example.com/orders", "s3cret", client)(_order_event())


def test_webhook_url_needs_a_secret():
    with pytest.raises(ValueError, match="WEBHOOK_SIGNING_SECRET"):
        WebhookHandler("https://hooks.example.com/orders", None)


# ---------- wiring ----------


@pytest.mark.parametrize(
    ("name", "queue"),
    [("email", "email-queue"), ("audit", "audit-queue"), ("webhook", "webhook-queue"), ("payments", "payments.fifo")],
)
def test_every_worker_builds_from_settings(env, monkeypatch, name, queue):
    from worker.__main__ import build_worker

    for key, value in {"EMAIL_QUEUE_NAME": "email-queue", "AUDIT_QUEUE_NAME": "audit-queue", "WEBHOOK_QUEUE_NAME": "webhook-queue"}.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()

    queue_name, handler = build_worker(name, get_settings())
    assert queue_name == queue
    assert callable(handler)
