# Implementation plan: closing the gaps with the architecture diagram

What is still missing compared with [`diagrams/aws-arch.jpeg`](diagrams/aws-arch.jpeg), and how to add each piece **from the AWS Console**. CLI equivalents are given where they are shorter.

Region for everything: **us-east-1 (N. Virginia)**. Check the region selector at the top right of the console before each step.

## Status

| # | Task | Status |
|---|---|---|
| 1 | SNS filter policies + raw message delivery | ✅ Done |
| 2 | CloudWatch alarms + alerts topic + log retention | ✅ Done |
| 3 | Self-healing instances (ASG ELB health check, faster drain, start app on boot) | ✅ Done (CPU scaling skipped on purpose) |
| 4 | Save orders to DynamoDB (code) + `GET /orders` | ✅ Done and deployed |
| 5 | Use the Secrets Manager secret in the app (API key) | ✅ Done and deployed |
| 7 | Queue workers (email, audit, webhook, payments) | 🟡 Code done (`worker/`); AWS setup in [7. AWS setup](#aws-setup-console) to do, then deploy |

Suggested order: **1 → 2 → 3** (console only, about an hour in total) → **4** → **5** → **7**.

## Resources that already exist

| Resource | Name / ID |
|---|---|
| Load balancer | `eventdriven-alb` (`eventdriven-alb-1330003223.us-east-1.elb.amazonaws.com`) |
| Target group | `eventdriven-alb-tg` (HTTP :80, health check `/health`) |
| Auto Scaling group | `eventdriven-autoscale` (launch template `eventdriven-template`) |
| Instance role | `eventdriven-ec2-role` |
| GitHub deploy role | `eventdriven-github-deploy` (OIDC, `main` only) |
| ECR repository | `eventdriven` (keeps the latest 5 images) |
| SNS topic | `order-events.fifo` |
| SQS queues | `email-queue`, `audit-queue`, `webhook-queue` (+ `*-dlq`), `payments.fifo` (+ `payments-dlq.fifo`) |
| DynamoDB tables | `orders`, `processed-events` |
| Secret | `eventdriven/api` (keys `API_KEY`, `WEBHOOK_SIGNING_SECRET`) |
| Log group | `/eventdriven/api` |

---

## 1. SNS filter policies + raw message delivery

**Why:** today the three subscriptions have no filter, so every queue gets every event (a cancelled order lands in `email-queue`). Messages also arrive wrapped in an SNS envelope instead of the app's `Event` JSON.

**Target:**

| Subscription (queue) | Filter policy | Raw delivery |
|---|---|---|
| `email-queue` | `{"event_type": ["order.created"]}` | On |
| `audit-queue` | `{"event_type": ["order.created", "order.cancelled"]}` | On |
| `webhook-queue` | `{"event_type": ["order.created", "order.cancelled"]}` | On |

The app already sends `event_type` as a message attribute (`app/publisher.py`), so the filter works on message attributes.

**Console:**

1. Open **Amazon SNS → Topics → `order-events.fifo`**.
2. In the **Subscriptions** tab, click the subscription whose endpoint ends in `email-queue`.
3. Click **Edit**.
4. Expand **Subscription filter policy**, turn it **on**, choose **Message attributes**, and paste the policy from the table above.
5. Expand **Raw message delivery** and turn **Enable raw message delivery** on.
6. Click **Save changes**.
7. Repeat for `audit-queue` and `webhook-queue`.

**Clean up the old test messages:** **Amazon SQS → Queues →** select each queue **→ Purge → type `purge` → Purge**.

**Verify:**

```bash
ALB=http://eventdriven-alb-1330003223.us-east-1.elb.amazonaws.com
curl -X POST $ALB/orders/test-1/cancel
```

Then in **SQS → `audit-queue` → Send and receive messages → Poll for messages**: one message, and its body is the plain event JSON (starts with `{"event_id": ...`, no `"Type": "Notification"`). `email-queue` should stay empty.

---

## 2. CloudWatch alarms + alerts topic + log retention

### 2a. Alerts topic with email

1. **Amazon SNS → Topics → Create topic**.
2. Type **Standard**, name `eventdriven-alerts`. **Create topic**.
3. **Create subscription** → Protocol **Email** → Endpoint: your email → **Create subscription**.
4. Open the email from AWS and click **Confirm subscription**. The subscription status must change from *Pending confirmation* to *Confirmed*.

### 2b. Alarms

For every alarm: **CloudWatch → Alarms → All alarms → Create alarm → Select metric**, then on the last steps choose **In alarm → Send a notification to `eventdriven-alerts`**.

| Alarm name | Where to find the metric | Statistic / period | Condition |
|---|---|---|---|
| `eventdriven-unhealthy-hosts` | **ApplicationELB → Per AppELB, per TG Metrics** → `eventdriven-alb-tg` → `UnHealthyHostCount` | Maximum / 1 min | `> 0` for **2 of 2** datapoints |
| `eventdriven-target-5xx` | **ApplicationELB → Per AppELB Metrics** → `eventdriven-alb` → `HTTPCode_Target_5XX_Count` | Sum / 5 min | `>= 5` |
| `eventdriven-elb-5xx` (502/503 from the ALB itself) | **ApplicationELB → Per AppELB Metrics** → `eventdriven-alb` → `HTTPCode_ELB_5XX_Count` | Sum / 5 min | `>= 5` |
| `eventdriven-email-dlq` | **SQS → Queue Metrics** → `email-dlq` → `ApproximateNumberOfMessagesVisible` | Maximum / 1 min | `> 0` |
| `eventdriven-audit-dlq` | same, `audit-dlq` | Maximum / 1 min | `> 0` |
| `eventdriven-webhook-dlq` | same, `webhook-dlq` | Maximum / 1 min | `> 0` |
| `eventdriven-payments-dlq` | same, `payments-dlq.fifo` | Maximum / 1 min | `> 0` |

For the two 5XX alarms, under **Additional configuration → Missing data treatment**, choose **Treat missing data as good (not breaching)**: no traffic means no datapoints, which is not a problem.

### 2c. Log retention

**CloudWatch → Log groups → `/eventdriven/api` → Actions → Edit retention setting → 1 month → Save.**

CLI: `aws logs put-retention-policy --log-group-name /eventdriven/api --retention-in-days 30`

**Verify:** force one alarm to fire and check you get the email:

```bash
aws cloudwatch set-alarm-state --alarm-name eventdriven-email-dlq --state-value ALARM --state-reason "test"
```

It returns to OK on its own at the next evaluation.

---

## 3. Self-healing instances

**Why:** the ASG health check type is `EC2`, so an instance whose app is down is never replaced. New instances from launch template v5 only install Docker, so they serve nothing until the next deploy. The target group waits 300 s before removing a target, which slows every deploy.

### 3a. ASG uses the load balancer health check

**EC2 → Auto Scaling groups → `eventdriven-autoscale` → Details tab → Health checks → Edit**

- Turn on **Elastic Load Balancing health checks**.
- **Health check grace period:** `300` seconds (time for user data to install Docker and start the app).
- **Update**.

### 3b. Shorter deregistration delay

**EC2 → Target groups → `eventdriven-alb-tg` → Attributes tab → Edit → Deregistration delay: `30` seconds → Save changes.**

### 3c. Start the latest image on boot

New instances should serve traffic straight away. The deploy workflow already has a step **"Remove pre-Kamal container"** that deletes a container named `api`, so the next Kamal deploy takes over cleanly.

**EC2 → Launch templates → `eventdriven-template` → Actions → Modify template (Create new version)**

- **Source template version:** the latest (5).
- **Template version description:** `bootstrap + run latest image`.
- **Advanced details → User data:** keep the existing script and **append**:

```bash
# Serve straight away with the newest image. The next Kamal deploy removes
# this container (workflow step "Remove pre-Kamal container") and takes over.
snap install aws-cli --classic || true
REGISTRY=725335002518.dkr.ecr.us-east-1.amazonaws.com
/snap/bin/aws ecr get-login-password --region us-east-1 | docker login --username AWS --password-stdin $REGISTRY
docker run -d --name api --restart unless-stopped -p 80:8000 \
  -e APP_ENV=prod -e LOG_LEVEL=INFO -e AWS_REGION=us-east-1 \
  -e SNS_TOPIC_ARN=arn:aws:sns:us-east-1:725335002518:order-events.fifo \
  -e PAYMENTS_FIFO_QUEUE_NAME=payments.fifo -e ORDERS_TABLE=orders -e APP_SECRET_ID=eventdriven/api \
  --log-driver=awslogs --log-opt awslogs-region=us-east-1 \
  --log-opt awslogs-group=/eventdriven/api --log-opt awslogs-create-group=true \
  $REGISTRY/eventdriven:latest
```

- **Create template version**.

Then point the ASG at it: **Auto Scaling groups → `eventdriven-autoscale` → Details → Launch template → Edit → Version: the new one → Update**.

> Keep the env vars here in step with `env:` in `config/deploy.yml`. When you add new ones (task 4, 5, 7), add them in both places.

### 3d. Optional: scale on CPU

- **Group details → Edit:** Desired `2`, Min `1`, Max `3`.
- **Automatic scaling tab → Create dynamic scaling policy:** type **Target tracking**, metric **Average CPU utilization**, target `60`.

**Verify:** **Auto Scaling groups → `eventdriven-autoscale` → Instance refresh tab → Start instance refresh** (minimum healthy 50%). Keep `curl $ALB/health` running in a loop: it should stay `200` the whole time and the new targets should turn healthy without running a deploy.

---

## 4. Save orders to DynamoDB (code)

> **Done.** `app/orders.py`, new routes `GET /orders` and `GET /orders/{order_id}`, inline policy `eventdriven-orders-table` on `eventdriven-ec2-role`, `ORDERS_TABLE` in `config/deploy.yml`. The notes below describe what was built.

The `orders` table exists (partition key `order_id`). The API only publishes events today.

**Code changes:**

1. `app/config.py`: add `orders_table: str`.
2. New `app/orders.py` (or inside `publisher.py`): a small repository with a boto3 DynamoDB client built like the SNS/SQS clients (same session, `endpoint_url`, so LocalStack still works).
3. `POST /orders`:
   - `put_item` with `order_id`, `customer_email`, `total` (store as string or `Decimal`, not float), `currency`, `status = "created"`, `created_at`.
   - `ConditionExpression="attribute_not_exists(order_id)"`. On `ConditionalCheckFailedException` return **409 Conflict**.
   - Publish the event **after** the write succeeds.
4. `POST /orders/{id}/cancel`: `update_item` to set `status = "cancelled"` with `ConditionExpression="attribute_exists(order_id)"`. On failure return **404**.
5. Tests (`test/test_api.py`): create the `orders` table in the moto fixture; test the happy path, duplicate order → 409, cancelling an unknown order → 404.

**Config, in both places:** `ORDERS_TABLE: orders` under `env.clear` in `config/deploy.yml`, and `-e ORDERS_TABLE=orders` in the launch template user data (task 3c).

**IAM (console):** **IAM → Roles → `eventdriven-ec2-role` → Add permissions → Create inline policy → JSON:**

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Action": ["dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:GetItem"],
    "Resource": "arn:aws:dynamodb:us-east-1:725335002518:table/orders"
  }]
}
```

Name it `eventdriven-orders-table` → **Create policy**.

**Verify:** after deploying, `POST /orders` twice with the same `order_id` gives 202 then 409, and **DynamoDB → Tables → `orders` → Explore table items** shows the order.

---

## 5. Use the secret in the app

> **Done.** `app/config.py` reads `eventdriven/api` at startup when `APP_SECRET_ID` is set (and refuses to start if it can't), `app/auth.py` checks `X-API-Key` on all `/orders` and `/payments` routes. `APP_SECRET_ID` is in `config/deploy.yml`. The notes below describe what was built.

The secret is already created: **Secrets Manager → `eventdriven/api`**, with keys `API_KEY` and `WEBHOOK_SIGNING_SECRET`. The instance role can already read it (inline policy `eventdriven-app-secret`). To see the values: open the secret → **Retrieve secret value**.

**Code changes:**

1. `app/config.py`: add `app_secret_id: str | None = None`, `api_key: str | None = None`, `webhook_signing_secret: str | None = None`. If `app_secret_id` is set, call `secretsmanager.get_secret_value` once at startup and fill the two values from the JSON. Locally, set `API_KEY` directly in `.env`.
2. A FastAPI dependency that compares the `X-API-Key` header to `api_key` with `secrets.compare_digest` and returns **401** on mismatch. Add it to `POST /orders`, `POST /orders/{id}/cancel`, `POST /payments`. **Do not** add it to `/health` or `/ready`: the ALB calls `/health` without headers.
3. Tests: requests without the header get 401, with the header get 202.

**Config:** `APP_SECRET_ID: eventdriven/api` in `config/deploy.yml` and the launch template user data.

> Once deployed, every client must send `X-API-Key: <value>`. Update anything that calls the API (curl scripts, Postman) at the same time.

**Rotating the key later:** **Secrets Manager → `eventdriven/api` → Overview → Retrieve secret value → Edit**, change `API_KEY`, **Save**, then re-run the Deploy workflow (the app reads the secret at startup).

---

## 7. Queue workers

### What was built

Plain **boto3 long-polling SQS consumers**, not Celery: Celery's SQS transport only reads messages in its own (Kombu) format, not the raw event JSON SNS delivers. One process, `python -m worker`, runs one thread per queue. It ships in the same Docker image as the API and runs as a second Kamal role.

```
worker/
  __main__.py      # python -m worker [email] [audit] [webhook] [payments]  (default: all)
  consumer.py      # receive -> dedupe -> handle -> delete, one queue
  ledger.py        # processed-events table: which consumer finished which event
  handlers/
    email.py       # email-queue    -> SES confirmation (logs only until SES_SENDER_EMAIL is set)
    audit.py       # audit-queue    -> one JSON line per event on the `audit` logger
    webhook.py     # webhook-queue  -> signed POST to WEBHOOK_TARGET_URL (logs only until set)
    payments.py    # payments.fifo  -> order status `paid` in the orders table
```

**The loop, per queue** (`worker/consumer.py`):

1. `receive_message` with 20 s long polling, up to 10 messages.
2. Parse the body as `Event` (raw delivery; an SNS envelope is unwrapped too).
3. Skip it if `processed-events` already has `(event_id, consumer)`.
4. Run the handler. Success: record it in `processed-events`, then delete the message. Exception: leave the message; SQS retries it after the visibility timeout and moves it to the DLQ after 3 attempts, which fires the task 2 alarm.
5. FIFO: when one message fails, the rest of its group in that batch is left too, so payments are never applied out of order.
6. SIGTERM (a deploy) finishes the batch in hand, then exits.

The ledger record is written **after** the handler succeeds, so a failed attempt is retried, not skipped. Handlers are written to be safe to run twice anyway: `mark_paid` with the same `payment_id` is a no-op, and webhooks carry `X-Event-Id` for the receiver to dedupe.

**Payments:** an unknown order, a cancelled order or a second, different payment for a paid order raises. After 3 tries the message is in `payments-dlq.fifo` and the alarm emails you.

### AWS setup (console)

**1. Recreate `processed-events` with the right sort key.** The table's sort key is spelled `consumet`; the code uses `consumer`. The table is empty, so recreate it:
**DynamoDB → Tables → `processed-events` → Actions → Delete table**, then **Create table**:
- Table name `processed-events`
- Partition key `event_id` (String), Sort key `consumer` (String)
- Table settings: **Customize settings** → Capacity mode **On-demand** → Create.

Then **Additional settings → Time to Live (TTL) → Turn on**, attribute name `expires_at`. Records then delete themselves after 7 days.

**2. Worker permissions.** **IAM → Roles → `eventdriven-ec2-role` → Add permissions → Create inline policy → JSON**, name `eventdriven-workers`:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "ConsumeQueues",
      "Effect": "Allow",
      "Action": ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility", "sqs:GetQueueUrl", "sqs:GetQueueAttributes"],
      "Resource": [
        "arn:aws:sqs:us-east-1:725335002518:email-queue",
        "arn:aws:sqs:us-east-1:725335002518:audit-queue",
        "arn:aws:sqs:us-east-1:725335002518:webhook-queue",
        "arn:aws:sqs:us-east-1:725335002518:payments.fifo"
      ]
    },
    {
      "Sid": "IdempotencyLedger",
      "Effect": "Allow",
      "Action": ["dynamodb:GetItem", "dynamodb:PutItem"],
      "Resource": "arn:aws:dynamodb:us-east-1:725335002518:table/processed-events"
    },
    {
      "Sid": "OrderEmails",
      "Effect": "Allow",
      "Action": "ses:SendEmail",
      "Resource": "*"
    }
  ]
}
```

`dynamodb:UpdateItem` on `orders` (for payments) is already in `eventdriven-orders-table`.

**3. Optional: real emails.** **Amazon SES → Configuration → Identities → Create identity → Email address** → enter the sender → click the link in the verification email. New accounts are in the **SES sandbox** and can only send *to* verified addresses, so verify your test recipient the same way. Then set `SES_SENDER_EMAIL` in `config/deploy.yml`.

**4. Optional: real webhooks.** Get a test URL (for example from webhook.site) and set `WEBHOOK_TARGET_URL` in `config/deploy.yml`. The signing secret is already in `eventdriven/api`.

**5. Clean up old test data first.** `payments.fifo` holds one smoke-test payment for `ord-smoke-1`, an order that doesn't exist. The payments worker would retry it 3 times and dead-letter it, and the alarm would email you. Purge it: **SQS → `payments.fifo` → Purge**.

### Deploy with Kamal

Already in `config/deploy.yml`: a `workers` role on the same hosts, `cmd: python -m worker`, no proxy, plus the queue and table names in `env.clear`. After the AWS setup above, merge `develop` into `main`; the workflow deploys both roles.

If workers later need to scale separately from the API, give them their own ASG and host lookup.

### Tests (moto)

`test/test_worker.py`: handled once and deleted; duplicate skipped; same event handled once per queue; failing handler leaves the message; unreadable message left for the DLQ; FIFO group held back after a failure; payment marks the order paid (and is a no-op when repeated); payments for unknown, cancelled or already-paid orders fail; SES send; audit line; webhook signature; non-2xx webhook raises. `test/` is no longer git-ignored, so CI runs them before every deploy.

### Verify in AWS

1. `POST /orders` → within seconds, `email-queue` and `audit-queue` are empty again (**SQS → Queues**, column *Messages available*).
2. **DynamoDB → `processed-events` → Explore table items** shows one row per event and consumer.
3. **CloudWatch → Log groups → `/eventdriven/api`** shows the worker log lines.
4. Point `WEBHOOK_TARGET_URL` at a URL that returns 500: after 3 tries the message is in `webhook-dlq` and the alarm email arrives.

### Later

- **DLQ review:** a Lambda triggered by each DLQ that saves failed messages to S3.
- **Redrive:** **SQS → the DLQ → Start DLQ redrive** sends messages back to the source queue once the bug is fixed.
