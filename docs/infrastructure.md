# AWS infrastructure design

How `aws-eventdriven-lab` runs on AWS: the FastAPI container on EC2 behind an Application Load Balancer, in a dedicated VPC, with images in ECR, data in DynamoDB, secrets in Secrets Manager, and events through SNS and SQS.

Status: **design**. Nothing in this document exists in AWS yet. Section 12 lists the build order.

![AWS infrastructure](diagrams/aws-arch.jpeg)

Diagram source: `script/generate_aws_infra_diagram.py`.

---

## 1. Summary

| Concern | Choice |
|---|---|
| Region | `us-east-1`, two Availability Zones (A and B) |
| Network | Dedicated VPC `10.20.0.0/16`: 2 public and 2 private subnets |
| Entry point | Internet-facing Application Load Balancer in the public subnets |
| Compute | EC2 Auto Scaling group (Amazon Linux 2023, `t3.small`) in the private subnets, running the API as a Docker container |
| Images | Amazon ECR repository `eventdriven-api` |
| Database | DynamoDB: `orders` and `processed-events` tables, on-demand capacity |
| Secrets | Secrets Manager secret `eventdriven/api` |
| Messaging | SNS topic `order-events` → SQS queues with DLQs; `payments.fifo` (already in `terraform/main.tf`) |
| Outbound traffic | One NAT gateway; free gateway endpoints for DynamoDB and S3 |
| Access to hosts | SSM Session Manager only; no SSH, no bastion, no key pairs |
| AWS credentials | IAM instance role on EC2, GitHub OIDC role for CI; no long-lived access keys anywhere |
| Infrastructure as code | Terraform, state in S3 |
| CI/CD | GitHub Actions: build → push to ECR → deploy through SSM Run Command |

## 2. Request and data flow

1. A client calls `https://<alb-dns>/orders`.
2. The request enters through the Internet Gateway and reaches the ALB in a public subnet.
3. The ALB forwards it to a healthy EC2 instance on port `8000` in a private subnet.
4. The API container:
   - writes the order to the DynamoDB `orders` table (through the DynamoDB gateway endpoint);
   - publishes `order.created` to the SNS topic (through the NAT gateway).
5. SNS fans the event out to the SQS queues according to each subscription's filter policy.
6. Consumers (Celery workers, a later phase) read the queues. They record each `event_id` in `processed-events` so a redelivered message is processed only once.
7. A message that fails 3 times moves to its DLQ, and a CloudWatch alarm fires.

Payments skip SNS: `POST /payments` sends straight to `payments.fifo`, using `order_id` as the message group so each order's payments stay in order.

## 3. Network

### 3.1 VPC and subnets

| Subnet | AZ | CIDR | Route table | Holds |
|---|---|---|---|---|
| public-a | A | `10.20.0.0/24` | `0.0.0.0/0` → IGW | ALB node, NAT gateway |
| public-b | B | `10.20.1.0/24` | `0.0.0.0/0` → IGW | ALB node |
| private-a | A | `10.20.10.0/24` | `0.0.0.0/0` → NAT; DynamoDB and S3 prefix lists → gateway endpoints | EC2 |
| private-b | B | `10.20.11.0/24` | same as private-a (shared NAT in AZ A) | EC2 |

- VPC CIDR `10.20.0.0/16`, DNS hostnames and DNS resolution on.
- `10.20.0.0/16` does not overlap the `aws-vpc-infra` project, so the two VPCs can be peered later.
- The private subnets have no route from the internet. Instances get no public IP.

### 3.2 NAT gateway: one, not two

The instances need outbound HTTPS to ECR (auth and manifests), SNS, SQS, Secrets Manager, CloudWatch Logs and SSM. A single NAT gateway in AZ A covers both private subnets.

- **Trade-off:** if AZ A fails, instances in AZ B lose outbound access until it recovers.
- **For production:** add a second NAT gateway in AZ B, with one private route table per AZ. That is about +$33 a month.
- **Alternative:** interface VPC endpoints for every service instead of NAT. They cost more at this size (about $7 per endpoint per AZ per month, and around 7 endpoints are needed), so NAT stays the default.

### 3.3 Gateway endpoints (free)

| Endpoint | Why |
|---|---|
| DynamoDB | Table traffic stays on the AWS network and skips NAT data charges |
| S3 | ECR stores image layers in S3, so `docker pull` layer downloads skip NAT |

### 3.4 Security groups

| Group | Inbound | Outbound |
|---|---|---|
| `sg-alb` | TCP 80 and 443 from `0.0.0.0/0` | TCP 8000 to `sg-app` |
| `sg-app` | TCP 8000 from `sg-alb` only | TCP 443 to `0.0.0.0/0` (AWS APIs through NAT and endpoints) |

There is no port 22 anywhere. Shell access is through SSM Session Manager, which needs only outbound 443.

## 4. Load balancer

| Setting | Value |
|---|---|
| Type | Application Load Balancer, internet-facing, subnets public-a and public-b |
| Listener 80 | Forward to the target group. Once a domain and certificate exist, redirect 80 → 443 instead |
| Listener 443 | ACM certificate for the API domain, TLS policy `ELBSecurityPolicy-TLS13-1-2-2021-06`. Needs a domain, so it comes after the first deploy |
| Target group | HTTP, port 8000, target type `instance`, registered by the Auto Scaling group |
| Health check | `GET /health`, healthy at 2 passes, unhealthy at 3 failures, interval 15 s, matcher `200` |
| Deregistration delay | 30 s, so deploys drain quickly |
| Attributes | `drop_invalid_header_fields = true`; access logs to S3 optional |

**Why `/health` and not `/ready`:** `/ready` calls SNS and SQS. If those had a brief problem, every target would fail its check at once and the ALB would stop serving even requests that don't need AWS. `/health` only checks that the process is up. `/ready` is for deploy verification and alarms.

## 5. Compute: EC2 Auto Scaling group

| Setting | Value |
|---|---|
| AMI | Latest Amazon Linux 2023, looked up through the SSM public parameter `/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64` |
| Instance type | `t3.small` (2 vCPU, 2 GiB) |
| Capacity | min 1, desired 2, max 3, one instance per AZ when desired = 2 |
| Subnets | private-a, private-b |
| Health check | ELB type, grace period 120 s, so instances failing the ALB check are replaced |
| Scaling policy | Target tracking: average CPU 60 % (or `ALBRequestCountPerTarget` once there is real traffic) |
| Instance metadata | IMDSv2 required, hop limit 2 so the container can read role credentials |
| Root volume | 20 GiB gp3, encrypted |
| Launch template | Instance profile `eventdriven-ec2`, `sg-app`, user data below |

### 5.1 User data (first boot)

1. `dnf install -y docker`, then `systemctl enable --now docker`.
2. Log in to ECR: `aws ecr get-login-password | docker login --username AWS --password-stdin <account>.dkr.ecr.us-east-1.amazonaws.com`.
3. Read the image tag to run from the SSM parameter `/eventdriven/api/image-tag`.
4. Run the container:
   ```bash
   docker run -d --name api --restart always -p 8000:8000 \
     --log-driver awslogs --log-opt awslogs-group=/eventdriven/api --log-opt awslogs-region=us-east-1 \
     -e APP_ENV=prod -e LOG_LEVEL=INFO -e AWS_REGION=us-east-1 \
     -e SNS_TOPIC_ARN=<from terraform> -e PAYMENTS_FIFO_QUEUE_NAME=payments.fifo \
     -e ORDERS_TABLE=orders -e PROCESSED_EVENTS_TABLE=processed-events \
     -e APP_SECRET_ID=eventdriven/api \
     <account>.dkr.ecr.us-east-1.amazonaws.com/eventdriven-api:<tag>
   ```
5. Write the same steps to `/opt/eventdriven/deploy.sh`, so deploys reuse them.

Non-secret settings (ARNs, table and queue names) come from Terraform outputs, rendered into the user data. The container gets no `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` or `AWS_ENDPOINT_URL`, so boto3 uses the instance role. `app/config.py` already treats those as optional.

## 6. Container registry: ECR

| Setting | Value |
|---|---|
| Repository | `eventdriven-api`, private |
| Tags | Immutable; each image tagged with the git commit SHA |
| Scanning | Basic scan on push |
| Lifecycle policy | Keep the last 10 tagged images, expire untagged after 1 day |
| Encryption | AES-256 (default) |

## 7. Database: DynamoDB

Both tables use on-demand capacity, encryption at rest (AWS-owned key) and deletion protection.

### 7.1 `orders`

| Attribute | Type | Notes |
|---|---|---|
| `order_id` | S | **Partition key** |
| `customer_email` | S | |
| `total` | N | Stored as a number, written from `Decimal` |
| `currency` | S | |
| `status` | S | `CREATED`, `CANCELLED`, `PAID` |
| `created_at`, `updated_at` | S | ISO-8601 UTC |
| `last_event_id` | S | Event that last changed the order |

- Point-in-time recovery on.
- Optional GSI `customer_email-created_at` for "orders by customer".
- `POST /orders` writes with `ConditionExpression attribute_not_exists(order_id)`, so a duplicate order returns `409` instead of overwriting.

### 7.2 `processed-events`

| Attribute | Type | Notes |
|---|---|---|
| `event_id` | S | **Partition key** |
| `consumer` | S | **Sort key**: `email`, `audit`, `webhook`, `payments` |
| `expires_at` | N | **TTL attribute**: epoch seconds, now + 24 h |

A consumer claims an event with a conditional put (`attribute_not_exists(event_id)`). If the put fails, the event was already handled and the message is deleted. This replaces Redis `SET NX` on AWS, so no ElastiCache cluster is needed.

## 8. Secrets: Secrets Manager

| Secret | Contents |
|---|---|
| `eventdriven/api` | JSON, for example `{"API_KEY": "...", "WEBHOOK_SIGNING_SECRET": "..."}` |

- The API reads it once at startup with `GetSecretValue`, using `APP_SECRET_ID`, and keeps it in memory.
- **AWS access keys are never stored here.** The instance role replaces them.
- Encryption uses the AWS managed key `aws/secretsmanager`.
- Rotation isn't needed for app-generated values. Rotate manually by writing a new version, then restart the containers.
- Terraform creates the secret with a placeholder value and `ignore_changes` on the value, so real values are set out of band and never go into Terraform state:
  ```bash
  aws secretsmanager put-secret-value --secret-id eventdriven/api \
    --secret-string '{"API_KEY":"...","WEBHOOK_SIGNING_SECRET":"..."}'
  ```

## 9. Messaging

These are already defined in `terraform/main.tf`:

- SNS topic `order-events`.
- SQS queues `email-queue`, `audit-queue` and `webhook-queue`, each with a DLQ (`maxReceiveCount = 3`), raw message delivery and an `event_type` filter policy.
- A queue policy that lets only this topic send to the queues.
- `payments.fifo` with its FIFO DLQ `payments-dlq.fifo`.

## 10. IAM

### 10.1 EC2 instance role `eventdriven-ec2`

| Statement | Actions | Resource |
|---|---|---|
| ECR auth | `ecr:GetAuthorizationToken` | `*` (the API only allows `*`) |
| ECR pull | `ecr:BatchGetImage`, `ecr:GetDownloadUrlForLayer`, `ecr:BatchCheckLayerAvailability` | `eventdriven-api` repository |
| Read secret | `secretsmanager:GetSecretValue` | `eventdriven/api` secret |
| Orders | `dynamodb:PutItem`, `GetItem`, `UpdateItem`, `Query` | `orders` table and its indexes |
| Idempotency | `dynamodb:PutItem`, `GetItem` | `processed-events` table |
| Publish | `sns:Publish`, `sns:GetTopicAttributes` | `order-events` topic |
| Payments | `sqs:SendMessage`, `sqs:GetQueueUrl` | `payments.fifo` |
| Logs | `logs:CreateLogStream`, `logs:PutLogEvents` | `/eventdriven/api` log group |
| Image tag | `ssm:GetParameter` | `/eventdriven/api/*` |
| SSM agent | AWS managed policy `AmazonSSMManagedInstanceCore` | |

Workers, when added, get their own statements (`sqs:ReceiveMessage`, `sqs:DeleteMessage` and so on) on their queues.

### 10.2 GitHub Actions deploy role `eventdriven-github-deploy`

- **Trust:** GitHub OIDC provider `token.actions.githubusercontent.com`, limited to `repo:Suralmk/aws-eventdriven-lab:ref:refs/heads/main`. No access keys are stored in GitHub.
- **Permissions:**
  - ECR push to `eventdriven-api`;
  - `ssm:PutParameter` on `/eventdriven/api/image-tag`;
  - `ssm:SendCommand` limited to instances tagged `Project=aws-eventdriven-lab`, plus the `AWS-RunShellScript` document;
  - `ssm:GetCommandInvocation`.

## 11. Observability

| Item | Detail |
|---|---|
| Logs | Container stdout → CloudWatch Logs group `/eventdriven/api` (awslogs driver), 14-day retention |
| Alarm: unhealthy hosts | ALB `UnHealthyHostCount > 0` for 5 minutes |
| Alarm: errors | ALB `HTTPCode_Target_5XX_Count > 5` in 5 minutes |
| Alarm: latency | ALB `TargetResponseTime` p95 > 1 s |
| Alarm: DLQs | `ApproximateNumberOfMessagesVisible > 0` on every DLQ |
| Alarm: CPU | ASG average CPU > 80 % for 10 minutes |
| Notifications | All alarms → SNS topic `eventdriven-alerts` → email (`ALERT_EMAIL`) |

## 12. Deployment

### 12.1 First-time build order

1. **Terraform state:** an S3 bucket with versioning and encryption. State locking uses `use_lockfile = true` (Terraform 1.10+).
2. **Network:** VPC, subnets, IGW, NAT, route tables, gateway endpoints.
3. **Data and messaging:** DynamoDB tables, SNS, SQS (existing `main.tf`), Secrets Manager secret, ECR repository.
4. **IAM:** instance role and profile, GitHub OIDC provider and deploy role.
5. **Push the first image:** build and push to ECR, then set `/eventdriven/api/image-tag`.
6. **ALB and compute:** security groups, ALB, target group, launch template, Auto Scaling group.
7. **Monitoring:** log group, alarms, alert topic.
8. **Check:** `curl http://<alb-dns>/health` and `/ready`.

### 12.2 Every release (GitHub Actions on push to `main`)

1. Build the image, tagged with the commit SHA.
2. Push it to ECR.
3. `aws ssm put-parameter --name /eventdriven/api/image-tag --value <sha> --overwrite`.
4. `aws ssm send-command` to instances tagged `Project=aws-eventdriven-lab`, running `/opt/eventdriven/deploy.sh`. It pulls the new tag and restarts the container, one instance at a time (`max-concurrency 1`).
5. Poll `https://<alb-dns>/ready`. Fail the job if it doesn't return `200`.

AMI or launch-template changes roll out with an Auto Scaling **instance refresh** (minimum healthy 50 %) instead.

## 13. Terraform layout

```
terraform/
  versions.tf          provider, default tags, S3 backend
  variables.tf
  outputs.tf
  network.tf           VPC, subnets, IGW, NAT, routes, gateway endpoints
  security_groups.tf   sg-alb, sg-app
  alb.tf               ALB, target group, listeners
  ecr.tf               repository, lifecycle policy
  dynamodb.tf          orders, processed-events
  secrets.tf           eventdriven/api (placeholder value)
  main.tf              SNS + SQS (exists today)
  iam.tf               instance role/profile, GitHub OIDC deploy role
  compute.tf           launch template, Auto Scaling group, scaling policy
  monitoring.tf        log group, alarms, alert topic
  user_data.sh.tftpl   bootstrap + deploy script
```

## 14. Application changes this design needs

| Change | Where |
|---|---|
| Write orders to DynamoDB before publishing; return `409` on a duplicate `order_id`; cancel updates `status` | `app/routes.py`, new `app/repository.py` |
| New settings `ORDERS_TABLE`, `PROCESSED_EVENTS_TABLE`, `APP_SECRET_ID` | `app/config.py` |
| Load `eventdriven/api` from Secrets Manager at startup | `app/config.py` or `app/secrets.py` |
| No AWS keys or endpoint in production (works today: the fields are optional) | `.env` in production is not used |

**Known gap:** writing to DynamoDB and then publishing to SNS are two separate calls. If the publish fails after the write, the order exists but no event goes out. The API returns `503` so the client can retry. A later fix is a transactional outbox: enable DynamoDB Streams on `orders` and let a Lambda publish to SNS.

## 15. Estimated monthly cost (us-east-1, on-demand, light traffic)

| Item | Approx. USD / month |
|---|---|
| ALB (hours + low LCU) | 20 |
| NAT gateway (hours, before data) | 33 |
| 2 × EC2 `t3.small` | 30 |
| 2 × 20 GiB gp3 | 3 |
| Public IPv4 addresses (ALB ×2, NAT ×1) | 11 |
| DynamoDB on-demand, Secrets Manager (1 secret), ECR storage, CloudWatch logs | 3–5 |
| SNS / SQS | ~0 (free tier) |
| **Total** | **about $100** |

To cut cost in a lab:
- Set the Auto Scaling group to min 1 / desired 1 (−$15).
- Run `terraform destroy` when the stack isn't in use. NAT and ALB bill by the hour.

These are list-price estimates; check the AWS Pricing Calculator before relying on them.

## 16. Open decisions

| Decision | Default in this design |
|---|---|
| Domain name and HTTPS (ACM) | HTTP only until a domain exists |
| One NAT or one per AZ | One |
| Where the Celery workers run | Same Auto Scaling group as extra containers at first; their own group if load grows |
| Instance count | Desired 2 (one per AZ) |
