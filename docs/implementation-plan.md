# Implementation plan: closing the gaps with the architecture diagram

What is still missing compared with [`diagrams/aws-arch.jpeg`](diagrams/aws-arch.jpeg), and how to add each piece **from the AWS Console**. CLI equivalents are given where they are shorter.

Region for everything: **us-east-1 (N. Virginia)**. Check the region selector at the top right of the console before each step.

## Status

| # | Task | Status |
|---|---|---|
| 1 | SNS filter policies + raw message delivery | ☐ To do |
| 2 | CloudWatch alarms + alerts topic + log retention | ☐ To do |
| 3 | Self-healing instances (ASG ELB health check, faster drain, start app on boot) | ☐ To do |
| 4 | Save orders to DynamoDB (code) + `GET /orders` | ✅ Done (code, IAM, config); deploy by merging to `main` |
| 5 | Use the Secrets Manager secret in the app (API key) | ✅ Done (code, config); deploy by merging to `main` |
| 7 | Queue workers (email, audit, webhook, payments) | ☐ To do |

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

### Design

**Use plain boto3 consumers, not Celery.** Celery's SQS transport only understands messages in its own (Kombu) format, so it cannot read the raw event JSON that SNS delivers.

New package `worker/` in this repo, built into the same Docker image:

```
worker/
  __main__.py      # python -m worker --queues email-queue,audit-queue,...
  consumer.py      # the generic receive → dedupe → handle → delete loop
  handlers/
    email.py
    audit.py
    webhook.py
    payments.py
```

**`consumer.py` loop, per queue:**

1. `receive_message(WaitTimeSeconds=20, MaxNumberOfMessages=10)`: long polling, cheap when idle.
2. Parse the body as `Event` (raw delivery from task 1 makes this the plain JSON).
3. **Idempotency:** `put_item` into `processed-events` with `event_id` + `consumer` (the queue name) and `ConditionExpression="attribute_not_exists(event_id)"`. If it fails, the event was already handled: delete the message and continue.
4. Call the handler. On success → `delete_message`. On exception → log it and **leave the message**. SQS makes it visible again after the visibility timeout (30 s), and after 3 failures moves it to the DLQ, which fires the alarm from task 2.
5. On SIGTERM, finish the current batch and exit, so deploys don't lose work.

> Order matters in step 3: if the handler fails after the dedupe record is written, the retry is skipped. Simplest fix: write the dedupe record **after** the handler succeeds, and make handlers safe to run twice (conditional writes, idempotent webhooks with the `event_id` in a header).

**Handlers:**

| Queue | Handler |
|---|---|
| `email-queue` | Send an order confirmation with **SES** `send_email`. Start by only logging until SES is set up (see below). |
| `audit-queue` | Write an append-only record (new DynamoDB table `audit-log`, or structured log lines). |
| `webhook-queue` | `POST` the event JSON to a configured `WEBHOOK_URL` with headers `X-Event-Id` and `X-Signature: sha256=HMAC_SHA256(WEBHOOK_SIGNING_SECRET, body)`. 5 s timeout; a non-2xx status raises, so SQS retries. |
| `payments.fifo` | `update_item` on `orders`: set `status = "paid"`, `payment_id`. FIFO + `MessageGroupId = order_id` keeps each order's payments in order. |

### AWS setup (console)

**IAM → Roles → `eventdriven-ec2-role` → Add permissions → Create inline policy → JSON**, name `eventdriven-workers`:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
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
      "Effect": "Allow",
      "Action": ["dynamodb:PutItem", "dynamodb:UpdateItem"],
      "Resource": [
        "arn:aws:dynamodb:us-east-1:725335002518:table/processed-events",
        "arn:aws:dynamodb:us-east-1:725335002518:table/orders"
      ]
    },
    {
      "Effect": "Allow",
      "Action": "ses:SendEmail",
      "Resource": "*"
    }
  ]
}
```

**SES (for the email worker):** **Amazon SES → Configuration → Identities → Create identity → Email address** → enter the sender address → **Create identity**, then click the link in the verification email. New accounts are in the **SES sandbox**: you can only send *to* verified addresses too, so verify your own test recipient the same way. Request production access later from **SES → Account dashboard**.

**Visibility timeout:** if a handler can take longer than 30 s (slow webhooks), raise it in **SQS → queue → Edit → Configuration → Visibility timeout** to at least 6× the handler timeout.

### Deploy with Kamal

Add a second role in `config/deploy.yml`. Workers are not web servers, so they get no proxy:

```yaml
servers:
  web:
    hosts: <%= ...same ASG lookup... %>
  workers:
    hosts: <%= ...same ASG lookup... %>
    cmd: python -m worker --queues email-queue,audit-queue,webhook-queue,payments.fifo
    proxy: false
```

Add `WEBHOOK_URL` to `env.clear`. If workers later need to scale separately from the API, give them their own ASG and a separate host lookup.

### Tests (moto)

- A message is handled once and deleted.
- The same `event_id` delivered twice is handled once.
- A failing handler leaves the message in the queue.
- The webhook signature matches `HMAC_SHA256(secret, body)`.

> `test/` is currently in `.gitignore`, so CI skips tests. Remove that line and commit the tests so the Deploy workflow runs them before every deploy.

### Verify in AWS

1. `POST /orders` → within seconds, `email-queue` and `audit-queue` are empty again (**SQS → Queues**, column *Messages available*).
2. **DynamoDB → `processed-events` → Explore table items** shows one row per event and consumer.
3. **CloudWatch → Log groups → `/eventdriven/api`** shows the worker log lines.
4. Point `WEBHOOK_URL` at a URL that returns 500: after 3 tries the message is in `webhook-dlq` and the alarm email arrives.

### Later

- **DLQ review:** a Lambda triggered by each DLQ that saves failed messages to S3.
- **Redrive:** **SQS → the DLQ → Start DLQ redrive** sends messages back to the source queue once the bug is fixed.
