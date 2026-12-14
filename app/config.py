from functools import lru_cache
from pathlib import Path

from pydantic import field_validator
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

    @field_validator("aws_endpoint_url", "aws_access_key_id", "aws_secret_access_key", mode="before")
    @classmethod
    def _empty_is_none(cls, value: str | None) -> str | None:
        return value or None


@lru_cache
def get_settings() -> Settings:
    return Settings()
