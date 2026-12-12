"""Render docs/diagrams/architecture.png.

    python script/generate_architecture_diagram.py
"""

from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import FancyArrowPatch, FancyBboxPatch  # noqa: E402

OUT = Path(__file__).resolve().parent.parent / "docs" / "diagrams" / "architecture.png"

# Palette: AWS service families + neutral app components.
COLORS = {
    "client": ("#F3F4F6", "#6B7280"),
    "api": ("#DBEAFE", "#1D4ED8"),
    "sns": ("#FCE7F3", "#BE185D"),
    "sqs": ("#FCE7F3", "#BE185D"),
    "worker": ("#DCFCE7", "#15803D"),
    "dlq": ("#FEE2E2", "#B91C1C"),
    "lambda": ("#FFEDD5", "#C2410C"),
    "store": ("#E0E7FF", "#4338CA"),
    "watch": ("#FEF9C3", "#A16207"),
}

fig, ax = plt.subplots(figsize=(16, 9), dpi=150)
ax.set_xlim(0, 160)
ax.set_ylim(0, 90)
ax.axis("off")
fig.patch.set_facecolor("white")


def box(x, y, w, h, title, sub="", kind="api", bold=False, fs=10.5):
    fill, edge = COLORS[kind]
    ax.add_patch(
        FancyBboxPatch(
            (x, y), w, h,
            boxstyle="round,pad=0.4,rounding_size=1.6",
            fc=fill, ec=edge, lw=2.4 if bold else 1.6,
        )
    )
    cy = y + h / 2
    if sub:
        ax.text(x + w / 2, cy + 1.6, title, ha="center", va="center", fontsize=fs, weight="bold", color="#111827")
        ax.text(x + w / 2, cy - 2.0, sub, ha="center", va="center", fontsize=8, color="#374151")
    else:
        ax.text(x + w / 2, cy, title, ha="center", va="center", fontsize=10.5, weight="bold", color="#111827")
    return (x, y, w, h)


def right(b):
    return (b[0] + b[2] + 0.4, b[1] + b[3] / 2)


def left(b):
    return (b[0] - 0.4, b[1] + b[3] / 2)


def bottom(b):
    return (b[0] + b[2] / 2, b[1] - 0.4)


def top(b):
    return (b[0] + b[2] / 2, b[1] + b[3] + 0.4)


def arrow(p, q, label="", color="#374151", style="-", rad=0.0, label_offset=(0, 1.4)):
    ax.add_patch(
        FancyArrowPatch(
            p, q, arrowstyle="-|>", mutation_scale=14, lw=1.4, color=color,
            linestyle=style, connectionstyle=f"arc3,rad={rad}",
        )
    )
    if label:
        mx, my = (p[0] + q[0]) / 2 + label_offset[0], (p[1] + q[1]) / 2 + label_offset[1]
        ax.text(mx, my, label, ha="center", va="center", fontsize=7.5, color=color,
                bbox=dict(boxstyle="round,pad=0.2", fc="white", ec="none"))


# Title
ax.text(3, 86, "aws-eventdriven-lab — event-driven order pipeline", fontsize=16, weight="bold", color="#111827")
ax.text(3, 82, "FastAPI publishes once to SNS; filter policies fan events out to SQS queues; failures land in DLQs.",
        fontsize=9.5, color="#4B5563")

# Column 1: client + API
client = box(3, 52, 17, 9, "Client", "curl / frontend", "client")
api = box(3, 28, 17, 18, "FastAPI", "POST /orders\nPOST /payments\nGET /health · /ready", "api", bold=True)
arrow(bottom(client), top(api), "HTTP")

# Column 2: SNS + FIFO
sns = box(30, 44, 20, 11, "SNS topic", "order-events", "sns")
fifo = box(30, 14, 20, 11, "SQS FIFO", "payments.fifo", "sqs")
arrow(right(api), left(sns), "Publish\nattr: event_type", rad=-0.15, label_offset=(-1, 3))
arrow(right(api), left(fifo), "SendMessage\ngroup = order_id", rad=0.15, label_offset=(-1, -3))

# Column 3: queues
email_q = box(62, 62, 20, 9, "email-queue", "order.created", "sqs")
audit_q = box(62, 48, 20, 9, "audit-queue", "all order events", "sqs")
hook_q = box(62, 34, 20, 9, "webhook-queue", "filter policy", "sqs")
for q in (email_q, audit_q, hook_q):
    arrow(right(sns), left(q))
ax.text(56, 58, "filter\npolicies", ha="center", fontsize=7.5, color="#BE185D", style="italic")

# Column 4: workers
email_w = box(92, 62, 20, 9, "Email worker", "Celery → SES", "worker")
audit_w = box(92, 48, 20, 9, "Audit worker", "Celery", "worker")
hook_w = box(92, 34, 20, 9, "Webhook worker", "Celery → HTTP", "worker")
pay_c = box(92, 14, 20, 11, "Payments worker", "boto3 long-poll", "worker")
for q, w in ((email_q, email_w), (audit_q, audit_w), (hook_q, hook_w)):
    arrow(right(q), left(w))
arrow(right(fifo), left(pay_c), "ordered per order_id")

redis = box(92, 74, 20, 8, "Redis", "idempotency keys", "store")
arrow(top(email_w), bottom(redis), color="#4338CA", style="--")

# Failure path
dlq = box(121, 44, 17, 11, "DLQs", "maxReceiveCount 3", "dlq")
for w in (email_w, audit_w, hook_w, pay_c):
    arrow(right(w), left(dlq), color="#B91C1C", style="--")
ax.text(129.5, 58, "redrive after\n3 failed receives", ha="center", fontsize=7.5, color="#B91C1C")

lam = box(142, 52, 16, 9, "Lambda", "DLQ processor", "lambda")
s3 = box(142, 38, 16, 9, "S3 / DynamoDB", "failed payloads", "store", fs=9.5)
alarm = box(121, 22, 17, 10, "CloudWatch", "alarm: DLQ depth", "watch")
email_alert = box(142, 22, 16, 10, "SNS alerts", "→ email", "sns")
arrow((138.4, 52.5), left(lam), color="#C2410C")
arrow(bottom(lam), top(s3), color="#C2410C")
arrow(bottom(dlq), top(alarm), "metric", color="#A16207")
arrow(right(alarm), left(email_alert), color="#A16207")

# Legend
legend = [("api", "FastAPI (this repo)"), ("sns", "SNS / SQS"), ("worker", "Consumers"),
          ("dlq", "Failure path"), ("lambda", "Lambda"), ("watch", "Monitoring"), ("store", "Storage")]
lx = 3
for kind, label in legend:
    fill, edge = COLORS[kind]
    ax.add_patch(FancyBboxPatch((lx, 3), 2.4, 2.4, boxstyle="round,pad=0.2", fc=fill, ec=edge, lw=1.2))
    ax.text(lx + 3.6, 4.2, label, va="center", fontsize=8, color="#374151")
    lx += 22

ax.text(157, 1, "Local: LocalStack  ·  Cloud: Terraform", ha="right", fontsize=7.5, color="#6B7280")

OUT.parent.mkdir(parents=True, exist_ok=True)
fig.savefig(OUT, bbox_inches="tight", facecolor="white")
print(f"wrote {OUT}")
