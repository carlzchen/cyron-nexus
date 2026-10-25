"""Session-scoped container fixtures (architecture.md section 8). Planner-owned.

Use via `pytest_plugins = ["nexus_common.testing.fixtures"]`. Containers start lazily only when a test
requests the fixture, so pure unit tests need no Docker. All ports are random (parallel-safe).
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest

os.environ.setdefault("NEXUS_ENV", "test")
os.environ.setdefault("NEXUS_LLM_FAKE", "true")


@pytest.fixture(scope="session")
def pg_urls() -> Iterator[dict[str, str]]:
    """Start pgvector/pgvector:pg16, apply all migrations, create role nexus_app.
    Yields {"owner": ..., "app": ...} SQLAlchemy URLs and exports NEXUS_DATABASE_URL / NEXUS_DATABASE_OWNER_URL."""
    from testcontainers.postgres import PostgresContainer

    from nexus_common.config import get_settings
    from nexus_common.db.migrate import apply_all

    with PostgresContainer(
        "pgvector/pgvector:pg16", username="nexus_owner", password="owner", dbname="nexus", driver="psycopg"
    ) as c:
        owner = c.get_connection_url()
        apply_all(owner, app_role_password="app")
        app_url = owner.replace("nexus_owner:owner@", "nexus_app:app@")
        os.environ["NEXUS_DATABASE_OWNER_URL"] = owner
        os.environ["NEXUS_DATABASE_URL"] = app_url
        get_settings.cache_clear()
        yield {"owner": owner, "app": app_url}


@pytest.fixture(scope="session")
def redis_url() -> Iterator[str]:
    from testcontainers.redis import RedisContainer

    from nexus_common.config import get_settings

    with RedisContainer("redis:7-alpine") as c:
        url = f"redis://{c.get_container_host_ip()}:{c.get_exposed_port(6379)}/0"
        os.environ["NEXUS_REDIS_URL"] = url
        get_settings.cache_clear()
        yield url


@pytest.fixture(scope="session")
def neo4j_conf() -> Iterator[dict[str, str]]:
    from testcontainers.neo4j import Neo4jContainer

    from nexus_common.config import get_settings

    with Neo4jContainer("neo4j:5-community", password="nexus-neo4j") as c:
        uri = c.get_connection_url()
        os.environ["NEXUS_NEO4J_URI"] = uri
        os.environ["NEXUS_NEO4J_PASSWORD"] = "nexus-neo4j"
        get_settings.cache_clear()
        yield {"uri": uri, "user": "neo4j", "password": "nexus-neo4j"}


@pytest.fixture(scope="session")
def rabbitmq_url() -> Iterator[str]:
    from testcontainers.rabbitmq import RabbitMqContainer

    from nexus_common.config import get_settings

    with RabbitMqContainer("rabbitmq:3-management-alpine") as c:
        url = f"amqp://guest:guest@{c.get_container_host_ip()}:{c.get_exposed_port(5672)}//"
        os.environ["NEXUS_BROKER_URL"] = url
        get_settings.cache_clear()
        yield url
