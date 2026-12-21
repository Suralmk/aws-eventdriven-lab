# Workers changelog

This page explains what was added for the **queue workers** (task 7), file by file, in simple words.

**Status:** the code is written and all 52 tests pass. It is **not committed, pushed or deployed yet**, and it has not run against real AWS yet.

---

## The big picture

Before this change, the API put messages into four SQS queues, but **nothing read them**. The messages just waited there.

Now there are **workers**. A worker is a small program that:

1. waits for a message in its queue,
2. reads the message,
3. does a job with it (send an email, save a record, call a URL, mark an order as paid),
4. deletes the message when the job worked.

If the job fails, the message is **not** deleted. SQS gives it back to the worker later and the worker tries again. After 3 failed tries, SQS moves the message to the queue's **DLQ** (dead-letter queue), and the CloudWatch alarm sends you an email.

### What kind of workers are they?

They are **plain Python programs that use boto3** (Amazon's Python library) to read from SQS.

We did **not** use Celery. Celery can only read messages written in its own special format, and SNS sends plain JSON, so Celery cannot read our messages.

All four workers run inside **one process** (`python -m worker`). Each worker gets its **own thread**, so they work at the same time without waiting for each other.

### The four workers

| Worker | Reads from | What it does |
|---|---|---|
| `email` | `email-queue` | Sends an "order received" email to the customer with Amazon SES. |
| `audit` | `audit-queue` | Writes a short record of every order event into the logs, so you have a history. |
| `webhook` | `webhook-queue` | Sends the event to another system's URL, with a signature so that system knows it came from us. |
| `payments` | `payments.fifo` | Changes the order's status to `paid` in DynamoDB. |

### What "the same message twice" means, and how we handle it

SQS promises to deliver every message **at least once**. Sometimes it delivers the same message **twice**. Without protection, a customer could get two emails, for example.

To stop this, the workers keep a **ledger** (a list) in the DynamoDB table `processed-events`. After a worker finishes an event, it writes down: "worker X finished event Y". Before it starts an event, it checks the list. If the event is already there, it skips it.

The record is written **after** the job succeeds, never before. If we wrote it before and the job then failed, the retry would see the record and skip the event, and the job would never be done.

---

## New files

### `worker/__init__.py`

A tiny file that turns the `worker` folder into a Python package. It holds a short description of what the package is and how to start it.

### `worker/__main__.py`: starting the workers

This is the file that runs when you type `python -m worker`.

What it does:

- **Chooses which workers to run.** With no arguments it runs all four. You can also run only some, for example `python -m worker audit payments`.
- **Reads the settings** (queue names, table names, secrets) with the same settings code the API uses.
- **Checks the settings first.** If a queue name or the `PROCESSED_EVENTS_TABLE` name is missing, it stops at once with a clear error, instead of failing later.
- **Builds each worker** (function `build_worker`): it connects each worker to its queue and its job.
- **Starts one thread per worker.** Each thread gets its own AWS connection, because boto3's DynamoDB connections are not safe to share between threads.
- **Stops cleanly.** When Docker or Kamal stops the container (during a deploy), it sends a stop signal. The workers finish the messages they are holding, then exit. So a deploy does not lose messages.

### `worker/consumer.py`: the loop that reads a queue

This is the heart of the workers. The class `QueueConsumer` does the same steps for every queue:

1. **Ask SQS for messages.** It waits up to 20 seconds for messages to arrive, and takes up to 10 at a time. Waiting like this ("long polling") means an empty queue costs almost nothing.
2. **Read the message** into an `Event`. If SNS wrapped the event in its own envelope, the code unwraps it.
3. **Check the ledger.** If this worker already finished this event, skip it and delete the message.
4. **Run the job** (the "handler").
5. **If the job worked:** write it in the ledger, then delete the message.
6. **If the job failed:** write the error in the log and leave the message. SQS will retry it.

Some extra details:

- **Broken messages.** If a message is not valid JSON or is not a real event, the worker logs an error and leaves it. Retrying cannot fix it, so after 3 tries it goes to the DLQ, where a person can look at it.
- **Payments must stay in order.** In `payments.fifo`, all payments for one order share a group. If one payment fails, the worker does not touch the next payments of that order in the same batch. This stops a later payment from being applied before an earlier one.
- **If SQS itself has a problem** (for example, a network error), the worker waits 5 seconds and tries again, instead of crashing.
- **If writing to the ledger fails** after the job worked, the message is still deleted. The job is already done, so the worst case is that a duplicate later runs the job once more. That is safe, because every job is written to be safe to run twice.

### `worker/ledger.py`: the "already done" list

The class `ProcessedEvents` talks to the DynamoDB table `processed-events`.

- `seen(event_id, consumer)`: has this worker already finished this event?
- `record(event_id, consumer)`: write down that this worker finished this event.

Each record is identified by **two things**: the event ID **and** the worker (queue) name. This matters because one event goes to several queues. For example, a new order goes to both `email-queue` and `audit-queue`, and **both** workers must handle it.

Each record also has an `expires_at` time, 7 days later. When TTL is turned on in DynamoDB, old records delete themselves, so the table does not grow forever.

If two workers finish the same event at the same moment, the second write is simply ignored. That is not an error.

### `worker/handlers/__init__.py`

Explains the rule every job ("handler") follows: **finish normally** when the job worked, **raise an error** when it failed (so SQS retries), and **be safe to run twice**.

### `worker/handlers/email.py`: order confirmation email

- Only acts on `order.created` events. Anything else is ignored with a warning, because the SNS filter should never send it here.
- Builds a short email: subject "Order ord-123 received", with the order total.
- Sends it with **Amazon SES**.
- **If `SES_SENDER_EMAIL` is not set**, it does not send anything. It only writes in the log what it *would* send. This lets you deploy before SES is set up.

### `worker/handlers/audit.py`: audit history

- Writes **one JSON line per event** to the log, with the event ID, the type (created or cancelled), the time, the order ID and the status.
- In AWS these lines go to CloudWatch Logs (`/eventdriven/api`). You can search them in **CloudWatch → Logs Insights**, for example to see everything that happened to one order.

### `worker/handlers/webhook.py`: calling another system

- Sends the event as JSON to `WEBHOOK_TARGET_URL` with an HTTP `POST`.
- Adds these headers:
  - `X-Event-Id`: the event's ID, so the other system can ignore duplicates.
  - `X-Event-Type`: for example `order.created`.
  - `X-Signature`: a **signature** made from the message and our secret (`WEBHOOK_SIGNING_SECRET` from Secrets Manager). The other system makes the same signature with the same secret. If they match, it knows the message really came from us and was not changed.
- Waits at most **5 seconds** for an answer.
- If the other system answers with an error (anything that is not 2xx), the worker treats it as a failure, so SQS retries.
- **If `WEBHOOK_TARGET_URL` is not set**, it only writes in the log what it *would* send.
- If the URL is set but the secret is missing, it refuses to start, because unsigned webhooks are not safe.

### `worker/handlers/payments.py`: marking orders as paid

- Only acts on `payment.captured` events.
- Changes the order in DynamoDB to `status = paid` and saves the `payment_id`.
- **The same payment twice is fine:** the second time nothing changes.
- **These cases fail on purpose**, so the message ends in the DLQ and the alarm tells you:
  - the order does not exist,
  - the order was cancelled,
  - the order was already paid by a **different** payment.

### `test/test_worker.py`: tests for the workers

21 tests that run against a **fake AWS** (the `moto` library), so they need no real account and cost nothing. They check that:

- a message is handled once and then deleted,
- the same message twice is handled only once,
- one event on two queues is handled by both workers,
- a failing job leaves the message for a retry,
- a broken message is left for the DLQ,
- a failed payment holds back the later payments of the same order,
- an SNS envelope is unwrapped,
- payments mark the order paid, and the bad cases (unknown, cancelled, already paid) fail,
- the email is sent through SES, or only logged when no sender is set,
- the audit line has the right fields,
- the webhook signature is correct, and an error answer causes a retry,
- every worker can be built from the settings.

### `test/conftest.py`: keeping tests separate from your `.env`

Before this, the tests also read your personal `.env` file. Your `.env` has an `API_KEY`, so 16 API tests failed with "401 Unauthorized". This file tells the tests to **ignore `.env`** and use only the values the tests set themselves.

---

## Changed files

### `app/orders.py`: orders store

- **New status `paid`**, next to `created` and `cancelled`.
- **New method `mark_paid(order_id, payment_id)`.** It moves an order from `created` to `paid`. If the order is already paid by the same payment, it does nothing (so a repeated message is safe).
- **The error `OrderAlreadyCancelled` was replaced by `OrderStatusConflict`.** The old name was wrong once orders can also be paid. The new error says what the order's real status is, for example "cancelled" or "paid by pay-1".
- **New helper `_condition_error`.** Both `set_status` and `mark_paid` use it to turn a failed DynamoDB check into the right error ("not found" or "wrong status"). This removes repeated code.
- Uses the new shared `aws_session` helper (see `app/config.py`).

### `app/routes.py`: API endpoints

- Uses the new `OrderStatusConflict` error.
- `POST /orders/{id}/cancel` now gives a correct message for every case: "is already cancelled" **or** "is already paid by pay-1". Before, it would wrongly say "already cancelled" for a paid order.

### `app/schemas.py`: API data shapes

- The `Order` returned by `GET /orders` and `GET /orders/{id}` now includes `payment_id` (empty until the order is paid).

### `app/config.py`: settings

- **New settings, used only by the workers.** They are optional, so the API still starts without them:
  - `EMAIL_QUEUE_NAME`, `AUDIT_QUEUE_NAME`, `WEBHOOK_QUEUE_NAME`: the queue names.
  - `PROCESSED_EVENTS_TABLE`: the ledger table.
  - `SES_SENDER_EMAIL`: the "from" address for emails.
  - `WEBHOOK_TARGET_URL`: where webhooks are sent.
  These use the same names that were already in your `.env`.
- **New shared helper `aws_session(settings)`.** Before, three files each had the same 5 lines to connect to AWS. Now they all call this one function.

### `app/publisher.py`: sending events

- Uses the shared `aws_session` helper instead of its own copy.
- Removed a blank line with stray spaces. No change in behavior.

### `config/deploy.yml`: Kamal deploy

- **New role `workers`.** On each instance, Kamal now runs **two containers** from the same image:
  - `web`: the API, behind kamal-proxy on port 80 (as before),
  - `workers`: runs `python -m worker`, with no proxy and no port, because it does not serve web traffic.
- The instance lookup (asking the Auto Scaling group for its instances) is now done **once** and used by both roles.
- **New environment values:** the three queue names and `PROCESSED_EVENTS_TABLE`.
- `SES_SENDER_EMAIL` and `WEBHOOK_TARGET_URL` are there but commented out. Fill them in when SES and a webhook URL are ready.

### `Dockerfile`

- Now also copies the `worker/` folder into the image, so the same image can run the API or the workers.

### `requirements.txt` and `requirements-dev.txt`: Python packages

- `httpx` (the library the webhook worker uses to send HTTP requests) moved from the test-only list to the main list, because the workers need it in production.
- The test list now asks `moto` for its DynamoDB support too.

### `.gitignore`

- Removed the line `test/`. Before, the tests were never saved in Git, so the deploy workflow skipped them. Now they will be committed, and **GitHub Actions will run all tests before every deploy**. A failing test stops the deploy.

### `.env.example`

- Added `PROCESSED_EVENTS_TABLE=processed-events`.

### `README.md`

- New **Workers** section with the table of the four workers.
- Project layout now lists `worker/`.
- Design notes explain why we use plain boto3 instead of Celery.
- The Testing section shows the real command: `python -m pytest -q`.
- The cancel endpoint now says it returns `409` if the order is "already cancelled **or paid**".

### `docs/implementation-plan.md`

- Tasks 1 to 5 are marked done.
- Task 7 now describes what was built, and lists the console steps that are still needed.

---

## What you still need to do in AWS before deploying

These steps are described in detail in `docs/implementation-plan.md`, section 7 "AWS setup".

1. **Recreate the `processed-events` table.** Its sort key is spelled `consumet` (a typo), but the code uses `consumer`. The table is empty, so delete it and create it again with partition key `event_id` and sort key `consumer`. Then turn on **TTL** with the attribute `expires_at`.
2. **Add the IAM inline policy `eventdriven-workers`** to the role `eventdriven-ec2-role`. It lets the workers read and delete messages from the 4 queues, use the ledger table, and send emails.
3. **Purge `payments.fifo`.** It still holds an old test payment for an order that does not exist. The worker would send it to the DLQ and the alarm would email you.
4. **Optional:** verify a sender email in SES and set `SES_SENDER_EMAIL`. Get a test URL (for example from webhook.site) and set `WEBHOOK_TARGET_URL`.

After that: commit, merge `develop` into `main`, and the deploy workflow runs the tests and deploys both the API and the workers.
