"""API key check for the business endpoints. The key comes from Secrets
Manager (APP_SECRET_ID) in AWS, or API_KEY in .env locally."""

import secrets

from fastapi import HTTPException, Security, status
from fastapi.security import APIKeyHeader

from app.config import get_settings

_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def require_api_key(api_key: str | None = Security(_api_key_header)) -> None:
    expected = get_settings().api_key
    if expected is None:
        # No key configured (local dev without one): the API is open.
        return
    if api_key is None or not secrets.compare_digest(api_key, expected.get_secret_value()):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing or invalid API key")
