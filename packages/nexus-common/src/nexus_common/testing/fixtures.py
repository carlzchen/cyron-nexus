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
    """Start pgvector/pgvector:pg16 as superuser, run nexus_common.bootstrap.bootstrap_cluster (non-superuser
    owner), apply migrations, load rule sets. Yields SQLAlchemy URLs {"owner", "app"} and exports
    NEXUS_DATABASE_URL / NEXUS_DATABASE_OWNER_URL. "owner" is subject to FORCE RLS like the app role."""
    from testcontainers.postgres import PostgresContainer

    from nexus_common.bootstrap import bootstrap_cluster, load_rulesets
    from nexus_common.config import get_settings
    from nexus_common.db.migrate import apply_all

    with PostgresContainer(
        "pgvector/pgvector:pg16", username="postgres", password="su", dbname="postgres", driver="psycopg"
    ) as c:
        su = c.get_connection_url()
        bootstrap_cluster(su, owner_password="owner")
        base = su.rsplit("@", 1)[1].rsplit("/", 1)[0]
        owner = f"postgresql+psycopg://nexus_owner:owner@{base}/nexus"
        app_url = f"postgresql+psycopg://nexus_app:app@{base}/nexus"
        apply_all(owner, app_role_password="app")
        load_rulesets(owner)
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
