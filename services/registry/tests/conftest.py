"""Service-level fixtures. Shared container fixtures come from nexus_common.testing.fixtures (root conftest)."""

from __future__ import annotations

import uuid

import psycopg
import pytest


def _dsn(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


@pytest.fixture
def org_id(pg_urls: dict[str, str]) -> uuid.UUID:
    """A fresh organisation for one test (orgs has no RLS, so seed it as the owner role)."""
    org = uuid.uuid4()
    with psycopg.connect(_dsn(pg_urls["owner"]), autocommit=True) as connection:
        connection.execute(
            "INSERT INTO orgs(id, code, name, kind, created_by, updated_by) "
            "VALUES (%s, %s, 'Registry test org', 'broker', 't', 't')",
            (org, f"reg-{org.hex[:10]}"),
        )
    return org
