"""Fixtures for ingest integration tests (PG/MinIO are the shared container fixtures)."""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest

from nexus_common.config import get_settings
from nexus_common.db import reset_engine
from nexus_common.resilience import reset_breakers
from nexus_common.resilience._redis import redis_client, reset_clients

MINIO_IMAGE = os.environ.get("NEXUS_TEST_MINIO_IMAGE", "pgsty/minio:latest")

_MINIO_ENV = {
    "NEXUS_MINIO_ENDPOINT": "endpoint",
    "NEXUS_MINIO_ACCESS_KEY": "access_key",
    "NEXUS_MINIO_SECRET_KEY": "secret_key",
}


@pytest.fixture(scope="session")
def minio_config() -> Iterator[dict[str, str]]:
    """One MinIO container for this service's tests; random port, so parallel workers are safe."""
    from testcontainers.community.minio import MinioContainer

    with MinioContainer(image=MINIO_IMAGE) as container:
        yield container.get_config()


@pytest.fixture
def minio(minio_config: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, str]]:
    for env_name, config_key in _MINIO_ENV.items():
        monkeypatch.setenv(env_name, minio_config[config_key])
    monkeypatch.setenv("NEXUS_MINIO_SECURE", "false")
    get_settings.cache_clear()
    yield minio_config
    get_settings.cache_clear()


@pytest.fixture
def database(pg_urls: dict[str, str]) -> Iterator[dict[str, str]]:
    get_settings.cache_clear()
    reset_engine()
    yield pg_urls
    reset_engine()


@pytest.fixture
def resilience(redis_url: str) -> Iterator[str]:
    """Fresh breaker state per test; a test that exercises timeouts must not open the breaker for the next one."""
    reset_clients()
    reset_breakers()
    client = redis_client()
    for name in ("sse", "szse"):
        keys = list(client.scan_iter(match=f"pybreaker:breaker:{name}:*"))
        if keys:
            client.delete(*keys)
    yield redis_url
    reset_clients()
    reset_breakers()
