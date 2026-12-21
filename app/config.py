import json
from functools import lru_cache
from pathlib import Path

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

APP_NAME = "aws-eventdriven-lab"
APP_VERSION = "0.1.0"

# Project-root .env, regardless of the directory uvicorn is started from.
ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


class Settings(BaseSettings):
    """All values come from the environment / .env (see .env.example).
    There are no hard-coded defaults: a missing value fails at startup."""

    model_config = SettingsConfigDict(env_file=ENV_FILE, extra="ignore")

    app_env: str
    log_level: str

    aws_region: str
    # Empty for real AWS (boto3 then uses its normal credential chain).
    aws_access_key_id: str | None = None
    aws_secret_access_key: str | None = None
    # Set for LocalStack, leave empty for real AWS.
    aws_endpoint_url: str | None = None

    sns_topic_arn: str
    payments_fifo_queue_name: str
    orders_table: str

    # Workers only (python -m worker); the API runs without them.
    email_queue_name: str | None = None
    audit_queue_name: str | None = None
    webhook_queue_name: str | None = None
    processed_events_table: str | None = None
    # Sender address verified in SES. Empty: the email worker only logs.
    ses_sender_email: str | None = None
    # Where the webhook worker POSTs events. Empty: it only logs.
    webhook_target_url: str | None = None

    # Secrets Manager secret holding API_KEY and WEBHOOK_SIGNING_SECRET.
    # When set, the values are read from it at startup (see get_settings).
    # Locally, leave it empty and set API_KEY directly, or leave both empty
    # to run without an API key.
    app_secret_id: str | None = None
    api_key: SecretStr | None = None
    webhook_signing_secret: SecretStr | None = None

    # Browser origins allowed to call the API (comma-separated), e.g. the
    # web/ console on Vercel. Empty: no CORS headers, browsers are refused.
    cors_origins: str | None = None

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip().rstrip("/") for o in (self.cors_origins or "").split(",") if o.strip()]

    @field_validator(
        "aws_endpoint_url",
        "aws_access_key_id",
        "aws_secret_access_key",
        "email_queue_name",
        "audit_queue_name",
        "webhook_queue_name",
        "processed_events_table",
        "ses_sender_email",
        "webhook_target_url",
        "app_secret_id",
        "api_key",
        "webhook_signing_secret",
        "cors_origins",
        mode="before",
    )
    @classmethod
    def _empty_is_none(cls, value: str | None) -> str | None:
        return value or None


def aws_session(settings: Settings) -> boto3.session.Session:
    """Credentials from .env are passed explicitly: pydantic-settings reads
    .env but does not export it, so boto3 would not otherwise see them. In
    AWS they are empty and boto3 uses the instance role."""
    return boto3.session.Session(
        region_name=settings.aws_region,
        aws_access_key_id=settings.aws_access_key_id,
        aws_secret_access_key=settings.aws_secret_access_key,
    )


def _load_secret(settings: Settings) -> dict[str, str]:
    """Read the JSON secret. Any failure stops startup: running without the
    API key would leave the API open."""
    client = aws_session(settings).client("secretsmanager", endpoint_url=settings.aws_endpoint_url)
    try:
        raw = client.get_secret_value(SecretId=settings.app_secret_id)["SecretString"]
        values = json.loads(raw)
    except (BotoCoreError, ClientError, KeyError, ValueError) as exc:
        raise RuntimeError(f"Cannot read secret {settings.app_secret_id!r}: {exc}") from exc
    if not isinstance(values, dict) or not values.get("API_KEY"):
        raise RuntimeError(f"Secret {settings.app_secret_id!r} has no API_KEY")
    return values


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    if settings.app_secret_id:
        values = _load_secret(settings)
        settings = settings.model_copy(
            update={
                "api_key": SecretStr(values["API_KEY"]),
                "webhook_signing_secret": SecretStr(values["WEBHOOK_SIGNING_SECRET"])
                if values.get("WEBHOOK_SIGNING_SECRET")
                else None,
            }
        )
    return settings
