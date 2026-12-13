"""Render docs/diagrams/aws-infrastructure.png (AWS hosting design).

    python script/generate_aws_infra_diagram.py
"""

from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import FancyArrowPatch, FancyBboxPatch, Rectangle  # noqa: E402

OUT = Path(__file__).resolve().parent.parent / "docs" / "diagrams" / "aws-infrastructure.png"

# AWS architecture-icon category colours.
C = {
    "compute": "#ED7100",
    "network": "#8C4FFF",
    "database": "#C925D1",
    "integration": "#E7157B",
    "security": "#DD344C",
    "mgmt": "#5A6B86",
    "container": "#ED7100",
    "storage": "#7AA116",
    "ext": "#545B64",
}

fig, ax = plt.subplots(figsize=(17, 11), dpi=150)
ax.set_xlim(0, 160)
ax.set_ylim(0, 106)
ax.axis("off")
fig.patch.set_facecolor("white")


def group(x, y, w, h, label, color, dashed=False, fill="none", label_color=None, fs=9.5):
    ax.add_patch(Rectangle((x, y), w, h, fill=fill != "none", fc=fill, ec=color, lw=1.4,
                           ls=(0, (4, 3)) if dashed else "-"))
    ax.text(x + 1, y + h - 1.2, label, ha="left", va="top", fontsize=fs, weight="bold",
            color=label_color or color)


def node(x, y, w, h, title, sub, color, fs=9.5):
    ax.add_patch(FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0.3,rounding_size=1.0",
                                fc="white", ec=color, lw=1.8))
    ax.add_patch(Rectangle((x - 0.3, y - 0.3), 1.6, h + 0.6, fc=color, ec="none"))
    cy = y + h / 2
    if sub:
        ax.text(x + w / 2 + 0.6, cy + 1.3, title, ha="center", va="center", fontsize=fs, weight="bold", color="#16191F")
        ax.text(x + w / 2 + 0.6, cy - 1.6, sub, ha="center", va="center", fontsize=7.3, color="#414750")
    else:
        ax.text(x + w / 2 + 0.6, cy, title, ha="center", va="center", fontsize=fs, weight="bold", color="#16191F")
    return (x, y, w, h)


def arrow(p, q, label="", color="#414750", style="-", rad=0.0, off=(0, 1.2), fs=7):
    ax.add_patch(FancyArrowPatch(p, q, arrowstyle="-|>", mutation_scale=12, lw=1.2, color=color,
                                 linestyle=style, connectionstyle=f"arc3,rad={rad}"))
    if label:
        ax.text((p[0] + q[0]) / 2 + off[0], (p[1] + q[1]) / 2 + off[1], label, ha="center", va="center",
                fontsize=fs, color=color, bbox=dict(boxstyle="round,pad=0.15", fc="white", ec="none"))


L = lambda b: (b[0] - 0.5, b[1] + b[3] / 2)  # noqa: E731
R = lambda b: (b[0] + b[2] + 0.5, b[1] + b[3] / 2)  # noqa: E731
T = lambda b: (b[0] + b[2] / 2, b[1] + b[3] + 0.5)  # noqa: E731
B = lambda b: (b[0] + b[2] / 2, b[1] - 0.5)  # noqa: E731

# ---------- Title ----------
ax.text(1, 104, "aws-eventdriven-lab — AWS infrastructure", fontsize=16, weight="bold", color="#16191F")
ax.text(1, 100.6, "FastAPI container on EC2 (Auto Scaling group) behind an ALB, in its own VPC. "
        "Image from ECR, data in DynamoDB, secrets in Secrets Manager, events via SNS → SQS.",
        fontsize=9, color="#414750")

# ---------- Outside AWS ----------
users = node(1.5, 58, 13, 9, "Users", "HTTPS clients", C["ext"])
cicd = node(117, 90.5, 40, 7.5, "GitHub Actions", "build → push to ECR → deploy via SSM", C["ext"])

# ---------- AWS Cloud / Region ----------
group(17, 3, 142, 85, "AWS Cloud  ·  us-east-1", "#232F3E", fill="none")

# ---------- VPC ----------
group(21, 6, 88, 76, "VPC  10.20.0.0/16", C["network"])
igw = node(17.8, 58.5, 9, 8, "IGW", "", C["network"], fs=8.5)

# Availability zones
group(29, 9, 38, 68.5, "Availability Zone A", "#147EBA", dashed=True, fs=8.5)
group(69, 9, 38, 68.5, "Availability Zone B", "#147EBA", dashed=True, fs=8.5)

# Public subnets
group(31, 51, 34, 22, "Public subnet  10.20.0.0/24", "#7AA116", fill="#F2F8EA", fs=8)
group(71, 51, 34, 22, "Public subnet  10.20.1.0/24", "#7AA116", fill="#F2F8EA", fs=8)

# Private subnets
group(31, 12, 34, 36, "Private subnet  10.20.10.0/24", "#147EBA", fill="#EAF3FB", fs=8)
group(71, 12, 34, 36, "Private subnet  10.20.11.0/24", "#147EBA", fill="#EAF3FB", fs=8)

alb = node(36, 61.5, 64, 7, "Application Load Balancer", "listener :80 / :443 (ACM)  →  target group :8000, health check /health", C["network"])
nat = node(35, 53, 20, 6, "NAT gateway", "", C["network"], fs=8.5)
ax.text(90, 55.5, "no NAT in AZ B:\none NAT keeps\nlab cost down", ha="left", va="center", fontsize=6.8, color="#5F6B7A", style="italic")

# Auto Scaling group spanning both private subnets
ax.add_patch(Rectangle((33, 23), 70, 21, fill=False, ec=C["compute"], lw=1.4, ls=(0, (4, 3))))
ax.text(68, 24.6, "Auto Scaling group  ·  min 1 / desired 2 / max 3  ·  sg-app: :8000 from ALB only, no SSH",
        ha="center", va="center", fontsize=7.3, weight="bold", color=C["compute"])
ec2a = node(36, 28, 26, 10, "EC2  t3.small", "AL2023 · Docker\nFastAPI container :8000", C["compute"])
ec2b = node(75, 28, 26, 10, "EC2  t3.small", "AL2023 · Docker\nFastAPI container :8000", C["compute"])

gwep = node(36, 14.5, 65, 6.5, "VPC gateway endpoints:  DynamoDB  ·  S3", "private, free route to DynamoDB and ECR image layers (S3)", C["network"], fs=8.5)

# ---------- Regional services ----------
group(115, 6, 43, 79, "Regional services", "#232F3E", fs=8.5)
svc_x, svc_w, svc_h = 118.5, 37, 7
ecr = node(svc_x, 74, svc_w, svc_h, "Amazon ECR", "eventdriven-api image repository", C["container"])
sm = node(svc_x, 65, svc_w, svc_h, "Secrets Manager", "eventdriven/api  (app secrets JSON)", C["security"])
ddb = node(svc_x, 56, svc_w, svc_h, "DynamoDB", "orders · processed-events (TTL)", C["database"])
sns = node(svc_x, 47, svc_w, svc_h, "SNS topic", "order-events", C["integration"])
sqs = node(svc_x, 38, svc_w, svc_h, "SQS queues + DLQs", "email · audit · webhook · payments.fifo", C["integration"])
cw = node(svc_x, 29, svc_w, svc_h, "CloudWatch", "container logs · ALB / DLQ alarms", C["mgmt"])
ssm = node(svc_x, 20, svc_w, svc_h, "Systems Manager", "Session Manager · Run Command deploys", C["mgmt"])
iam = node(svc_x, 11, svc_w, svc_h, "IAM instance role", "least privilege · no access keys on hosts", C["security"])

# ---------- Request path ----------
arrow(R(users), L(igw), "HTTPS")
arrow(R(igw), L(alb), rad=-0.1)
arrow((49, 61.2), T(ec2a))
arrow((88, 61.2), T(ec2b))
ax.text(68, 59.9, "sg-alb: 80/443 from internet", ha="center", fontsize=6.8, color="#B0084D",
        bbox=dict(boxstyle="round,pad=0.15", fc="white", ec="none"))

# Outbound HTTPS (ECR auth, SNS, SQS, Secrets Manager, ...) goes through the NAT gateway
arrow((40, 38.6), (40, 52.4), color=C["network"], style="--")
ax.text(41, 41, "via NAT", ha="left", va="center", fontsize=6.8, color=C["network"])

# Instances -> regional services
arrow((103.5, 33), (114.5, 33), "AWS APIs", color="#414750", off=(0, 1.4))
arrow((68.5, 22.8), T(gwep), color=C["database"], style="--")
arrow(R(gwep), (114.5, 17.75), "DynamoDB · S3", color=C["database"], off=(0, 1.4))

# SNS -> SQS fan-out
arrow(B(sns), T(sqs), "fan-out", color=C["integration"], off=(5, 0))

# CI/CD
arrow(B(cicd), T(ecr), "docker push", off=(6, 0))

# ---------- Legend ----------
items = [(C["network"], "Networking"), (C["compute"], "Compute / containers"), (C["database"], "Database"),
         (C["integration"], "App integration"), (C["security"], "Security"), (C["mgmt"], "Management")]
lx = 18
for color, label in items:
    ax.add_patch(Rectangle((lx, 0), 2, 1.6, fc=color, ec="none"))
    ax.text(lx + 2.8, 0.8, label, va="center", fontsize=8, color="#414750")
    lx += 22

OUT.parent.mkdir(parents=True, exist_ok=True)
fig.savefig(OUT, bbox_inches="tight", facecolor="white")
print(f"wrote {OUT}")
