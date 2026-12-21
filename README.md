# aws-eventdriven-lab

Event-driven order pipeline on AWS. FastAPI publishes events to **SNS**, which fans out to multiple **SQS** queues. **Celery** workers consume them with idempotent handlers, failed messages land in **dead-letter queues**, a **Lambda** captures them for review, and **CloudWatch** alarms alert on DLQ depth. Runs locally on **LocalStack** and deploys with **Terraform**.

## Architecture

![Architecture diagram](docs/diagrams/architecture.png)


<summary>Text version</summary>

```
                         ┌──────────────► email-queue ───► email worker ──► SES
                         │                    │
FastAPI ──► SNS topic ───┼──────────────► audit-queue ───► audit worker
POST /orders  order-events│                    │
                         └──────────────► webhook-queue ─► webhook worker
                                              │
                         payments.fifo ───► boto3 consumer (ordered by order_id)

Each queue ──(3 failed receives)──► DLQ ──► Lambda ──► S3/DynamoDB
                                      └──► CloudWatch alarm ──► SNS ──► email
```

</details>


## Why SNS → SQS instead of publishing to many queues directly

- **Decoupling:** the publisher doesn't know who consumes its events.
- **Extensibility:** add a consumer by adding a subscription, with no change to the API.
- **Filter policies:** each queue receives only the event types it needs (for example, `email-queue` gets only `order.created`).
- **One publish call:** no partial-failure handling across N separate sends.

Full write-up: [`docs/fanout-vs-direct-publish.md`](docs/fanout-vs-direct-publish.md)

## API (FastAPI layer)

| Method | Path | Description |
|---|---|---|
| `POST` | `/orders` | Save the order to DynamoDB `orders` (`status=created`), then publish `order.created`. `409` if the `order_id` exists |
| `POST` | `/orders/{order_id}/cancel` | Set `status=cancelled`, then publish `order.cancelled`. `404` if unknown, `409` if already cancelled or paid |
| `GET` | `/orders` | List saved orders, paginated: `?limit=20&next_token=...` |
| `GET` | `/orders/{order_id}` | One order with its current `status`; `404` if unknown |
| `POST` | `/payments` | Send `payment.captured` to `payments.fifo` (`MessageGroupId = order_id`, `MessageDeduplicationId = payment_id`) |
| `GET` | `/health` | Liveness: the process is up, no AWS calls |
| `GET` | `/ready` | Readiness: SNS topic and FIFO queue reachable; `503` if not |

**Authentication:** every endpoint except `/health` and `/ready` needs an `X-API-Key` header (`401` otherwise). In AWS the key is read at startup from the Secrets Manager secret named by `APP_SECRET_ID` (`eventdriven/api`); get it with `aws secretsmanager get-secret-value --secret-id eventdriven/api --query SecretString --output text`. Locally, set `API_KEY` in `.env`, or leave it empty to run without a key. In `/docs`, use **Authorize** to send it.

Publish endpoints return `202` with `event_id`, `event_type` and `message_id`, or `503` if AWS is unreachable. Every message uses one envelope (`event_id`, `event_type`, `version`, `occurred_at`, `data`); `event_id` is the idempotency key for consumers. Order events carry the order's current `status` in `data`. The order is saved before its event is published; if publishing fails the save is undone and the API returns `503`, so a retry is always safe. `event_type` is also set as an SNS message attribute so subscription filter policies can route on it. Interactive docs: `http://localhost:8000/docs`.

### Configuration

All settings come from `.env` in the project root (see `.env.example`); there are no hard-coded defaults, so a missing `SNS_TOPIC_ARN`, `PAYMENTS_FIFO_QUEUE_NAME`, `AWS_REGION`, `APP_ENV` or `LOG_LEVEL` fails at startup. Set `AWS_ENDPOINT_URL` for LocalStack and leave it empty for real AWS.

### Run the API alone

```bash
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt     # Windows; use .venv/bin/pip elsewhere
uvicorn app.main:app --reload
```

Or with Docker:

```bash
docker build -t eventdriven-api .
docker run --env-file .env -p 8000:8000 eventdriven-api
```

## AWS deployment

The API runs in its own VPC: EC2 Auto Scaling group behind an Application Load Balancer, image from ECR, data in DynamoDB, secrets in Secrets Manager.

SNS topic (FIFO): `arn:aws:sns:us-east-1:725335002518:order-events.fifo`. Set it as `SNS_TOPIC_ARN` in `.env`.

![AWS infrastructure](docs/diagrams/aws-arch.jpeg)

Full design (network, security groups, IAM, tables, deploy flow, cost): [`docs/infrastructure.md`](docs/infrastructure.md)

### Continuous deployment (Kamal)

Every push to `main` runs `.github/workflows/deploy.yml`: tests, then `kamal build push` to ECR and `kamal deploy` to the Auto Scaling group's instances.

- **Hosts:** `config/deploy.yml` looks up the InService instances of `eventdriven-autoscale` at deploy time.
- **SSH:** tunnelled through SSM Session Manager (`AWS-StartSSHSession`); instances stay private with no port 22 open.
- **AWS auth:** GitHub OIDC assumes `eventdriven-github-deploy` (trusted for `main` only). No AWS keys in GitHub.
- **Routing:** ALB :80 → kamal-proxy :80 → container :8000, health check `/health`.
- **GitHub settings:** secret `KAMAL_SSH_PRIVATE_KEY`, variable `AWS_DEPLOY_ROLE_ARN`.
- **New instances** from the ASG get Docker and the deploy key from the launch template, but no app until the next deploy (re-run the workflow).

## Workers

`python -m worker` consumes the queues with plain boto3 long polling, one thread per queue. It ships in the same image as the API and runs as the Kamal `workers` role.

| Worker | Queue | Does |
|---|---|---|
| `email` | `email-queue` | Order confirmation through SES (only logs until `SES_SENDER_EMAIL` is set) |
| `audit` | `audit-queue` | One JSON line per event on the `audit` logger (CloudWatch Logs) |
| `webhook` | `webhook-queue` | POSTs the event to `WEBHOOK_TARGET_URL` with `X-Signature: sha256=HMAC(WEBHOOK_SIGNING_SECRET, body)` (only logs until set) |
| `payments` | `payments.fifo` | Sets the order's `status=paid` and `payment_id` |

Each message is skipped if `processed-events` already has its `(event_id, consumer)`, deleted only after its handler succeeds, and otherwise left for SQS to retry and finally dead-letter. Run one worker locally with `python -m worker audit`.

## Features

- SNS topic with SQS subscriptions and per-queue filter policies
- Celery workers on the SQS broker (kombu transport) with exponential backoff and `max_retries=3`
- Idempotent consumers (Redis `SET NX` with TTL), because standard queues deliver at-least-once
- DLQs with `maxReceiveCount = 3`, plus a Lambda that logs, stores, and summarizes failed messages
- CloudWatch alarm on DLQ depth, with an SNS email subscription
- FIFO queue for payment events with a plain boto3 long-polling consumer (see [`docs/fifo-and-kombu-limits.md`](docs/fifo-and-kombu-limits.md))
- Terraform modules for the whole stack, with an optional CDK version
- Optional Grafana + Prometheus observability

## Tech stack

Python, FastAPI, Celery, boto3, Redis, PostgreSQL, SNS, SQS, Lambda, CloudWatch, SES, Terraform, LocalStack, Docker Compose.

## Getting started

### Prerequisites

- Docker and Docker Compose
- Python 3.11+
- Terraform 1.5+ (optional locally, required for real AWS)

### Run locally

```bash
cp .env.example .env
docker compose up -d --build
```

This runs the API on `http://localhost:8000` against the AWS account in `.env`. Set `SNS_TOPIC_ARN` to your real topic and leave `AWS_ENDPOINT_URL` empty. Check it is up with `curl http://localhost:8000/ready`; stop with `docker compose down`.

Publish an order:

```bash
curl -X POST http://localhost:8000/orders \
  -H "Content-Type: application/json" \
  -d '{"order_id": "ord-1001", "customer_email": "test@example.com", "total": 49.90}'
```

Watch the workers pick it up:

```bash
make logs
```

### Prove the failure path

```bash
make poison        # publishes a message built to fail 3 times
```

The message is retried 3 times, moves to the DLQ, the CloudWatch alarm fires, and the Lambda stores the payload for review. See [`docs/failure-walkthrough.md`](docs/failure-walkthrough.md).

## Project layout

```
app/            FastAPI app, event publisher, orders store
worker/         SQS consumers (email, audit, webhook, payments) and idempotency ledger
lambdas/        DLQ processor
terraform/      Terraform modules (and optional CDK)
observability/  Grafana, Prometheus, YACE, Logs Insights queries
script/         Diagram generator (LocalStack init, poison message, load test to come)
test/           Unit and LocalStack integration tests
docs/           Architecture, diagrams, write-ups
```

## Build phases

- [ ] Phase 1: local fan-out with LocalStack and filter policies
- [ ] Phase 2: Celery consumers and idempotency
- [ ] Phase 3: DLQs, Lambda processor, CloudWatch alarm
- [ ] Phase 4: FIFO queue for payments
- [ ] Phase 5: Terraform module (and optional CDK)
- [ ] Phase 6: diagrams, failure walkthrough, write-ups

## Design notes and gotchas

- **SNS envelope:** SNS wraps messages in a JSON envelope unless raw message delivery is enabled. Raw delivery is on; the workers unwrap an envelope anyway.
- **No Celery:** Celery's SQS transport only reads its own (Kombu) message format, so the workers are plain boto3 consumers.
- **Visibility timeout** must exceed the longest task runtime, or messages get processed twice.
- **No Celery result backend on SQS.** Use Redis or Postgres if results are needed.
- **ETA/countdown tasks** are limited by the visibility timeout, so avoid long delays.
- **FIFO:** kombu's SQS transport handles FIFO queues poorly, so `payments.fifo` uses a dedicated boto3 consumer.
- **SES is not a direct SNS subscriber.** The email worker calls SES. SNS email subscriptions are only used for alarm notifications.
- **Queue policies** allow only `sns.amazonaws.com` with `aws:SourceArn` set to the topic.

## Monitoring

CloudWatch alarms own DLQ depth alerts. Optional Grafana dashboards read CloudWatch for queue health, and Prometheus covers app-level metrics (API and Celery task success, failure, retries). Saved Logs Insights queries for tracing an event ID across workers are in `observability/logs-insights/`.

## Testing

```bash
pip install -r requirements-dev.txt
python -m pytest -q        # API and worker tests, AWS mocked with moto
```

CI runs the same tests before every deploy.

## License

MIT
