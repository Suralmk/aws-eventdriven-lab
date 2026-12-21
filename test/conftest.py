import pytest

from app.config import Settings


@pytest.fixture(autouse=True)
def _ignore_local_env_file(monkeypatch):
    """Tests configure everything through env vars; a developer's .env
    (API_KEY, real queue names...) must not leak in."""
    monkeypatch.setitem(Settings.model_config, "env_file", None)
