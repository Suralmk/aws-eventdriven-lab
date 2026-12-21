# aws-eventdriven-lab

An event-driven order pipeline on AWS. A FastAPI service saves orders to **DynamoDB** and publishes events to an **SNS** FIFO topic. SNS fans each event out to the **SQS** queues that need it, and a separate worker process consumes those queues: it sends emails through **SES**, writes an audit trail, calls an outside webhook, and marks orders as paid. Every consumer is idempotent, failed messages end up in **dead-letter queues**, and **CloudWatch** alarms email you when that happens.

The API and the workers run as Docker containers on an EC2 Auto Scaling group behind an Application Load Balancer, deployed by **Kamal** from GitHub Actions. A small React console in `web/` (hosted on Vercel) calls every endpoint for manual testing.

## Architecture

![Architecture diagram](assets/architecture.jpeg)

### Services by layer

| Layer | Service | Name | Role |
|---|---|---|---|
| Client | Vercel | `aws-eventdriven-lab.vercel.app` | Hosts the web console (`web/`) |
| Edge | Certificate Manager | `eventdriven-api.sura.work` | TLS certificate on the load balancer |
| Network | VPC | 2 AZs, 2 public + 2 private subnets | Isolates the stack |
| Network | Application Load Balancer | `eventdriven-alb` | Public entry point, HTTPS :443 and HTTP :80, health check `/health` |
| Network | NAT Gateway | | Outbound internet for the private subnets (SES, webhooks, AWS APIs) |
| Compute | EC2 Auto Scaling group | `eventdriven-autoscale` | Runs the `web` (API) and `workers` containers, in private subnets |
| Compute | ECR | `eventdriven` | Docker images, built by CI |
| Messaging | SNS (FIFO) | `order-events.fifo` | Fans order events out to queues, filtered by `event_type` |
| Messaging | SQS | `email-queue`, `audit-queue`, `webhook-queue` | One queue per consumer |
| Messaging | SQS (FIFO) | `payments.fifo` | Payments, ordered per order |
| Messaging | SQS | `email-dlq`, `audit-dlq`, `webhook-dlq`, `payments-dlq.fifo` | Messages that failed 3 times |
| Data | DynamoDB | `orders` | Orders and their status |
| Data | DynamoDB | `processed-events` | Idempotency ledger (`event_id` + `consumer`, TTL on `expires_at`) |
| Security | Secrets Manager | `eventdriven/api` | `API_KEY`, `WEBHOOK_SIGNING_SECRET` |
| Security | IAM | `eventdriven-ec2-role`, `eventdriven-github-deploy` | Instance permissions; CI deploy role through GitHub OIDC |
| Integration | SES | | Order confirmation emails |
| Observability | CloudWatch | log group `/eventdriven/api`, 7 alarms | Logs from both containers; DLQ and ALB alarms |
| Observability | SNS | `eventdriven-alerts` | Emails alarm notifications |
| CI/CD | GitHub Actions | `Deploy` workflow | Tests, builds, pushes and deploys on every push to `main` |

## How a request flows

### Create an order

1. The console (or any client) sends `POST /orders` with an `X-API-Key` header to `https://eventdriven-api.sura.work`.
2. The load balancer terminates TLS and forwards the request to the API container on one of the EC2 instances.
3. The API checks the key against the value it loaded from Secrets Manager at startup.
4. It saves the order in DynamoDB `orders` with `status=created`.
5. It publishes an `order.created` event to SNS `order-events.fifo` and returns `202 Accepted` with the `event_id`.
6. SNS delivers the event to every queue whose filter policy matches: `email-queue`, `audit-queue` and `webhook-queue`.
7. The worker container long-polls each queue. For every message it checks `processed-events` first, so an event that was already handled is skipped.
8. Each handler does its job: the email worker sends through SES, the audit worker writes a JSON line to CloudWatch Logs, and the webhook worker POSTs the event to the configured URL with an HMAC signature.
9. On success the worker records `(event_id, consumer)` in `processed-events` and deletes the message. On failure it leaves the message, so SQS retries it.

### Cancel an order

`POST /orders/{order_id}/cancel` sets `status=cancelled` in `orders` and publishes `order.cancelled`. The filter policies route it to `audit-queue` and `webhook-queue` only, so no email is sent.

### Pay for an order

`POST /payments` sends a `payment.captured` message straight to `payments.fifo`, with `MessageGroupId = order_id` so payments for one order are processed in order. The payments worker sets the order's `status=paid`. This path skips SNS because only one consumer needs it.

### When something fails

A message that fails 3 times moves to its queue's dead-letter queue. A CloudWatch alarm on that DLQ (`ApproximateNumberOfMessagesVisible > 0`) publishes to `eventdriven-alerts`, which emails you. The ALB has its own alarms for unhealthy hosts and 5xx responses. Once the cause is fixed, use **Start DLQ redrive** in the SQS console to send the messages back.

### Event routing

| Event | Published by | email-queue | audit-queue | webhook-queue | payments.fifo |
|---|---|:-:|:-:|:-:|:-:|
| `order.created` | `POST /orders` | ✓ | ✓ | ✓ | |
| `order.cancelled` | `POST /orders/{id}/cancel` | | ✓ | ✓ | |
| `payment.captured` | `POST /payments` | | | | ✓ |

## Why SNS → SQS instead of publishing to each queue

- **Decoupling:** the API doesn't know who consumes its events.
- **Easy to extend:** a new consumer is a new subscription, with no API change.
- **Filter policies:** each queue receives only the event types it needs.
- **One publish call:** no partial failure across several separate sends.

## API

| Method | Path | What it does |
|---|---|---|
| `POST` | `/orders` | Save the order (`status=created`), then publish `order.created`. `409` if the `order_id` exists |
| `POST` | `/orders/{order_id}/cancel` | Set `status=cancelled`, then publish `order.cancelled`. `404` if unknown, `409` if already cancelled or paid |
| `GET` | `/orders` | List orders, paginated: `?limit=20&next_token=...` |
| `GET` | `/orders/{order_id}` | One order with its current `status`. `404` if unknown |
| `POST` | `/payments` | Send `payment.captured` to `payments.fifo` (`MessageGroupId = order_id`, `MessageDeduplicationId = payment_id`) |
| `GET` | `/health` | Liveness: the process is up. No AWS calls |
| `GET` | `/ready` | Readiness: the SNS topic and the FIFO queue are reachable. `503` if not |

**Authentication:** every endpoint except `/health` and `/ready` needs an `X-API-Key` header, or it returns `401`. In AWS the key comes from the `eventdriven/api` secret:

```bash
aws secretsmanager get-secret-value --secret-id eventdriven/api --query SecretString --output text
```

Locally, set `API_KEY` in `.env`, or leave it empty to run without a key.

**Responses:** publishing endpoints return `202` with `event_id`, `event_type` and `message_id`, or `503` if AWS can't be reached. The order is saved before its event is published. If publishing fails, the save is undone and the API returns `503`, so retrying is always safe.

**Event envelope:** every message has the same shape, and `event_id` is what consumers use to detect duplicates.

```json
{
  "event_id": "4f1c…",
  "event_type": "order.created",
  "version": 1,
  "occurred_at": "2026-12-21T19:31:55Z",
  "data": { "order_id": "ord-1001", "customer_email": "you@example.com", "total": 49.9, "status": "created" }
}
```

`event_type` is also sent as an SNS message attribute, which is what the filter policies match on. Interactive docs are at `/docs`.

**CORS:** browsers may call the API only from the origins in `CORS_ORIGINS` (currently the Vercel console and `http://localhost:5173`).

## Workers

`python -m worker` consumes all four queues with plain boto3 long polling, one thread per queue. It ships in the same image as the API and runs as the Kamal `workers` role.

| Worker | Queue | Does |
|---|---|---|
| `email` | `email-queue` | Sends the order confirmation through SES (only logs until `SES_SENDER_EMAIL` is set) |
| `audit` | `audit-queue` | Writes one JSON line per event to the `audit` logger (CloudWatch Logs) |
| `webhook` | `webhook-queue` | POSTs the event to `WEBHOOK_TARGET_URL` with `X-Signature: sha256=HMAC(WEBHOOK_SIGNING_SECRET, body)` (only logs until set) |
| `payments` | `payments.fifo` | Sets the order's `status=paid` and `payment_id` |

**Idempotency:** SQS standard queues deliver at least once, so the same message can arrive twice. Before handling a message, the worker looks up `(event_id, consumer)` in `processed-events` and skips it if found. The row is written after the handler succeeds and expires after 7 days through DynamoDB TTL.

Run a single worker locally with `python -m worker audit`.

## Web console

`web/` is a Vite + React app with three tabs (Orders, Payments, Health) for exercising every endpoint by hand, with a trail of each request and response. It is deployed to Vercel on its own and is never part of the backend image or deploy. Setup and environment variables are in [`web/README.md`](web/README.md).

## Deployment

Every push to `main` runs `.github/workflows/deploy.yml`: tests first, then `kamal build push` to ECR and `kamal deploy` to the Auto Scaling group's instances. Pushes that only change `web/` skip it.

- **Hosts:** `config/deploy.yml` looks up the InService instances of `eventdriven-autoscale` at deploy time.
- **Roles:** `web` runs the API behind kamal-proxy; `workers` runs `python -m worker` with no proxy.
- **SSH:** tunnelled through SSM Session Manager (`AWS-StartSSHSession`). Instances stay in private subnets with no port 22 open.
- **AWS auth:** GitHub OIDC assumes `eventdriven-github-deploy`, trusted for `main` only. No AWS keys are stored in GitHub.
- **Routing:** ALB :443/:80 → kamal-proxy :80 → container :8000, health check `/health`.
- **GitHub settings:** secret `KAMAL_SSH_PRIVATE_KEY`, variable `AWS_DEPLOY_ROLE_ARN`.
- **New instances** launched by the Auto Scaling group get Docker and the deploy key from the launch template, but no app until the next deploy. Re-run the workflow to cover them.

The full infrastructure design (network, security groups, IAM, tables, cost) is in [`docs/infrastructure.md`](docs/infrastructure.md).

## Configuration

All settings come from environment variables; locally they are read from `.env` (see `.env.example`). A missing `SNS_TOPIC_ARN`, `PAYMENTS_FIFO_QUEUE_NAME`, `AWS_REGION`, `APP_ENV` or `LOG_LEVEL` stops the app at startup. In production the values are set in `config/deploy.yml`, and secrets are read from Secrets Manager with the instance role.

## Run locally

Requires Python 3.11+ (or Docker) and an AWS account with the resources above.

```bash
cp .env.example .env          # fill in your topic ARN, queue names and region
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt   # Windows; use .venv/bin/pip elsewhere
uvicorn app.main:app --reload
```

Or with Docker Compose:

```bash
docker compose up -d --build
curl http://localhost:8000/ready
```

Create an order:

```bash
curl -X POST http://localhost:8000/orders \
  -H "Content-Type: application/json" -H "X-API-Key: $API_KEY" \
  -d '{"order_id": "ord-1001", "customer_email": "test@example.com", "total": 49.90}'
```

Then start the workers in another terminal with `python -m worker` and watch them pick it up.

## Testing

```bash
pip install -r requirements-dev.txt
python -m pytest -q        # API and worker tests, with AWS mocked by moto
```

CI runs the same tests before every deploy.

## Project layout

```
app/        FastAPI app: routes, auth, event publisher, orders store, settings
worker/     SQS consumers (email, audit, webhook, payments) and the idempotency ledger
web/        Vite + React test console, deployed to Vercel
config/     Kamal deploy config (web and workers roles)
test/       API and worker tests
docs/       Infrastructure design, implementation plan, changelogs
assets/     Architecture diagram
script/     Diagram generators
```

## Design notes

- **Raw message delivery** is on for every SNS subscription, so queues receive the app's JSON directly. The workers still unwrap an SNS envelope if one arrives.
- **SNS FIFO to standard queues:** the topic is FIFO, but the email, audit and webhook queues are standard queues, which SNS allows. Ordering is only needed for payments, which use their own FIFO queue.
- **Plain boto3 consumers, not Celery:** Celery's SQS transport only reads its own message format and handles FIFO queues poorly.
- **Visibility timeout** must be longer than the slowest handler, or a message can be processed twice. The idempotency ledger covers that case too.
- **SES is called by the email worker**, not subscribed to SNS. SNS email subscriptions are used only for alarms.
- **Queue access policies** allow only `sns.amazonaws.com` with `aws:SourceArn` set to the topic.
- **SES sandbox:** until production access is granted, SES only sends to verified addresses.

## License

MIT
