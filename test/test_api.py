import json

import boto3
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from app.config import get_settings
from app.orders import get_order_store
from app.publisher import get_publisher

REGION = "us-east-1"


@pytest.fixture
def aws(monkeypatch):
    monkeypatch.setenv("AWS_REGION", REGION)
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    monkeypatch.setenv("AWS_ENDPOINT_URL", "")
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    monkeypatch.setenv("PAYMENTS_FIFO_QUEUE_NAME", "payments.fifo")
    monkeypatch.setenv("ORDERS_TABLE", "orders")
    with mock_aws():
        boto3.client("dynamodb", region_name=REGION).create_table(
            TableName="orders",
            KeySchema=[{"AttributeName": "order_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "order_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        sns = boto3.client("sns", region_name=REGION)
        sqs = boto3.client("sqs", region_name=REGION)
        topic_arn = sns.create_topic(Name="order-events")["TopicArn"]
        monkeypatch.setenv("SNS_TOPIC_ARN", topic_arn)

        def subscribe(name: str, event_types: list[str]) -> str:
            url = sqs.create_queue(QueueName=name)["QueueUrl"]
            arn = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
            sns.subscribe(
                TopicArn=topic_arn,
                Protocol="sqs",
                Endpoint=arn,
                Attributes={
                    "RawMessageDelivery": "true",
                    "FilterPolicy": json.dumps({"event_type": event_types}),
                },
            )
            return url

        queues = {
            "email": subscribe("email-queue", ["order.created"]),
            "audit": subscribe("audit-queue", ["order.created", "order.cancelled"]),
            "payments": sqs.create_queue(
                QueueName="payments.fifo",
                Attributes={"FifoQueue": "true"},
            )["QueueUrl"],
        }

        _clear_caches()
        yield sqs, queues
        _clear_caches()


def _clear_caches():
    get_settings.cache_clear()
    get_publisher.cache_clear()
    get_order_store.cache_clear()


@pytest.fixture
def client(aws):
    from app.main import app

    return TestClient(app)


def _drain(sqs, url):
    resp = sqs.receive_message(QueueUrl=url, MaxNumberOfMessages=10, MessageAttributeNames=["All"])
    return [json.loads(m["Body"]) for m in resp.get("Messages", [])]


def test_health(client):
    assert client.get("/health").json()["status"] == "healthy"


@pytest.mark.parametrize("path", ["/ready", "/health/ready"])
def test_ready(client, path):
    resp = client.get(path)
    assert resp.status_code == 200
    assert resp.json()["checks"] == {"sns": "ok", "sqs_payments_fifo": "ok"}


def test_create_order_fans_out(client, aws):
    sqs, queues = aws
    resp = client.post(
        "/orders",
        json={"order_id": "ord-1001", "customer_email": "test@example.com", "total": 49.90},
    )
    assert resp.status_code == 202
    body = resp.json()
    assert body["event_type"] == "order.created"

    for name in ("email", "audit"):
        [event] = _drain(sqs, queues[name])
        assert event["event_id"] == body["event_id"]
        assert event["data"]["order_id"] == "ord-1001"
        assert event["data"]["total"] == "49.90"


def test_cancel_filtered_out_of_email_queue(client, aws):
    sqs, queues = aws
    _create(client, "ord-1001")
    _drain(sqs, queues["email"]), _drain(sqs, queues["audit"])

    resp = client.post("/orders/ord-1001/cancel", json={"reason": "changed mind"})
    assert resp.status_code == 202

    assert _drain(sqs, queues["email"]) == []
    [event] = _drain(sqs, queues["audit"])
    assert event["event_type"] == "order.cancelled"
    assert event["data"] == {"order_id": "ord-1001", "reason": "changed mind", "status": "cancelled"}


def test_payment_goes_to_fifo(client, aws):
    sqs, queues = aws
    payload = {"payment_id": "pay-1", "order_id": "ord-1001", "amount": 49.90}
    first = client.post("/payments", json=payload)
    assert first.status_code == 202
    # Same payment_id is deduplicated by SQS FIFO.
    client.post("/payments", json=payload)

    resp = sqs.receive_message(QueueUrl=queues["payments"], MaxNumberOfMessages=10, AttributeNames=["All"])
    messages = resp["Messages"]
    assert len(messages) == 1
    assert messages[0]["Attributes"]["MessageGroupId"] == "ord-1001"
    assert json.loads(messages[0]["Body"])["event_type"] == "payment.captured"


def test_invalid_order_rejected(client):
    resp = client.post("/orders", json={"order_id": "x", "customer_email": "nope", "total": -1})
    assert resp.status_code == 422


def test_publish_failure_returns_503(client, monkeypatch):
    monkeypatch.setenv("SNS_TOPIC_ARN", "arn:aws:sns:us-east-1:123456789012:missing")
    _clear_caches()
    resp = client.post(
        "/orders",
        json={"order_id": "ord-1", "customer_email": "a@example.com", "total": 1},
    )
    assert resp.status_code == 503


def test_missing_config_fails(monkeypatch, tmp_path):
    from app.config import Settings

    monkeypatch.delenv("SNS_TOPIC_ARN", raising=False)
    with pytest.raises(Exception):
        Settings(_env_file=tmp_path / "missing.env")


def test_order_on_fifo_topic_uses_order_id_as_group(client, aws, monkeypatch):
    sqs, _ = aws
    sns = boto3.client("sns", region_name=REGION)
    topic_arn = sns.create_topic(
        Name="order-events.fifo",
        Attributes={"FifoTopic": "true", "ContentBasedDeduplication": "true"},
    )["TopicArn"]
    url = sqs.create_queue(QueueName="audit.fifo", Attributes={"FifoQueue": "true"})["QueueUrl"]
    arn = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    sns.subscribe(TopicArn=topic_arn, Protocol="sqs", Endpoint=arn, Attributes={"RawMessageDelivery": "true"})
    monkeypatch.setenv("SNS_TOPIC_ARN", topic_arn)
    _clear_caches()

    resp = client.post(
        "/orders",
        json={"order_id": "ord-2002", "customer_email": "a@example.com", "total": 10},
    )
    assert resp.status_code == 202

    msgs = sqs.receive_message(QueueUrl=url, AttributeNames=["All"])["Messages"]
    assert msgs[0]["Attributes"]["MessageGroupId"] == "ord-2002"

    cancel = client.post("/orders/ord-2002/cancel")
    assert cancel.status_code == 202


# ---------- Orders persisted in DynamoDB ----------


def _create(client, order_id, total=49.90):
    resp = client.post(
        "/orders",
        json={"order_id": order_id, "customer_email": "test@example.com", "total": total},
    )
    assert resp.status_code == 202, resp.text
    return resp


def test_created_order_is_saved_and_readable(client, aws):
    sqs, queues = aws
    _create(client, "ord-3001")

    resp = client.get("/orders/ord-3001")
    assert resp.status_code == 200
    order = resp.json()
    assert order["order_id"] == "ord-3001"
    assert order["status"] == "created"
    assert order["total"] == "49.90"
    assert order["customer_email"] == "test@example.com"
    assert order["created_at"] and order["updated_at"]

    [event] = _drain(sqs, queues["audit"])
    assert event["data"]["status"] == "created"


def test_duplicate_order_rejected_and_not_published(client, aws):
    sqs, queues = aws
    _create(client, "ord-3002")
    _drain(sqs, queues["audit"])

    resp = client.post(
        "/orders",
        json={"order_id": "ord-3002", "customer_email": "other@example.com", "total": 1},
    )
    assert resp.status_code == 409
    assert _drain(sqs, queues["audit"]) == []
    assert client.get("/orders/ord-3002").json()["customer_email"] == "test@example.com"


def test_cancel_updates_status(client):
    _create(client, "ord-3003")
    assert client.post("/orders/ord-3003/cancel", json={"reason": "too slow"}).status_code == 202

    order = client.get("/orders/ord-3003").json()
    assert order["status"] == "cancelled"
    assert order["cancel_reason"] == "too slow"


def test_cancel_unknown_order_404_and_not_published(client, aws):
    sqs, queues = aws
    assert client.post("/orders/nope/cancel").status_code == 404
    assert _drain(sqs, queues["audit"]) == []


def test_cancel_twice_409(client):
    _create(client, "ord-3004")
    assert client.post("/orders/ord-3004/cancel").status_code == 202
    assert client.post("/orders/ord-3004/cancel").status_code == 409


def test_get_unknown_order_404(client):
    assert client.get("/orders/missing").status_code == 404


def test_list_orders_paginates(client):
    for i in range(5):
        _create(client, f"ord-40{i}")

    seen, token = [], None
    for _ in range(10):
        params = {"limit": 2} | ({"next_token": token} if token else {})
        page = client.get("/orders", params=params).json()
        assert len(page["items"]) <= 2
        seen += [o["order_id"] for o in page["items"]]
        token = page["next_token"]
        if not token:
            break
    assert sorted(seen) == [f"ord-40{i}" for i in range(5)]


def test_list_orders_bad_token_400(client):
    assert client.get("/orders", params={"next_token": "not-a-token"}).status_code == 400


def test_order_removed_if_publish_fails(client, monkeypatch):
    monkeypatch.setenv("SNS_TOPIC_ARN", "arn:aws:sns:us-east-1:123456789012:missing")
    _clear_caches()
    resp = client.post(
        "/orders",
        json={"order_id": "ord-5001", "customer_email": "a@example.com", "total": 1},
    )
    assert resp.status_code == 503
    # No event went out, so the order must not exist either: the client can retry.
    assert client.get("/orders/ord-5001").status_code == 404


def test_cancel_reverted_if_publish_fails(client, monkeypatch):
    _create(client, "ord-5002")
    monkeypatch.setenv("SNS_TOPIC_ARN", "arn:aws:sns:us-east-1:123456789012:missing")
    _clear_caches()

    assert client.post("/orders/ord-5002/cancel").status_code == 503
    order = client.get("/orders/ord-5002").json()
    assert order["status"] == "created"


# ---------- Secrets Manager: API key ----------

SECRET = {"API_KEY": "k-123", "WEBHOOK_SIGNING_SECRET": "whsec-456"}


@pytest.fixture
def secured_client(aws, monkeypatch):
    boto3.client("secretsmanager", region_name=REGION).create_secret(
        Name="eventdriven/api", SecretString=json.dumps(SECRET)
    )
    monkeypatch.setenv("APP_SECRET_ID", "eventdriven/api")
    _clear_caches()
    from app.main import app

    return TestClient(app)


def test_secret_values_loaded_into_settings(secured_client):
    settings = get_settings()
    assert settings.api_key.get_secret_value() == "k-123"
    assert settings.webhook_signing_secret.get_secret_value() == "whsec-456"
    assert "k-123" not in repr(settings)


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("post", "/orders", {"order_id": "o-1", "customer_email": "a@example.com", "total": 1}),
        ("post", "/orders/o-1/cancel", None),
        ("get", "/orders", None),
        ("get", "/orders/o-1", None),
        ("post", "/payments", {"payment_id": "p-1", "order_id": "o-1", "amount": 1}),
    ],
)
def test_protected_endpoints_need_api_key(secured_client, method, path, body):
    kwargs = {"json": body} if body else {}
    assert getattr(secured_client, method)(path, **kwargs).status_code == 401
    wrong = getattr(secured_client, method)(path, headers={"X-API-Key": "nope"}, **kwargs)
    assert wrong.status_code == 401


def test_correct_api_key_accepted(secured_client):
    h = {"X-API-Key": "k-123"}
    order = {"order_id": "o-9", "customer_email": "a@example.com", "total": 1}
    assert secured_client.post("/orders", json=order, headers=h).status_code == 202
    assert secured_client.get("/orders/o-9", headers=h).status_code == 200


@pytest.mark.parametrize("path", ["/health", "/ready"])
def test_health_endpoints_stay_open(secured_client, path):
    assert secured_client.get(path).status_code == 200


def test_missing_secret_fails_startup(aws, monkeypatch):
    monkeypatch.setenv("APP_SECRET_ID", "does-not-exist")
    _clear_caches()
    with pytest.raises(RuntimeError, match="does-not-exist"):
        get_settings()


def test_secret_missing_api_key_fails_startup(aws, monkeypatch):
    boto3.client("secretsmanager", region_name=REGION).create_secret(
        Name="eventdriven/partial", SecretString=json.dumps({"WEBHOOK_SIGNING_SECRET": "x"})
    )
    monkeypatch.setenv("APP_SECRET_ID", "eventdriven/partial")
    _clear_caches()
    with pytest.raises(RuntimeError, match="API_KEY"):
        get_settings()


def _app_with_cors(monkeypatch, origins: str):
    import importlib

    import app.main

    monkeypatch.setenv("CORS_ORIGINS", origins)
    _clear_caches()
    return importlib.reload(app.main).app


def test_cors_allows_listed_origin(aws, monkeypatch):
    client = TestClient(_app_with_cors(monkeypatch, "https://console.example, http://localhost:5173/"))
    resp = client.options(
        "/orders",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "x-api-key, content-type",
        },
    )
    assert resp.status_code == 200
    assert resp.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert "x-api-key" in resp.headers["access-control-allow-headers"].lower()


def test_cors_refuses_other_origin(aws, monkeypatch):
    client = TestClient(_app_with_cors(monkeypatch, "https://console.example"))
    resp = client.get("/health", headers={"Origin": "https://evil.example"})
    assert resp.status_code == 200
    assert "access-control-allow-origin" not in resp.headers
