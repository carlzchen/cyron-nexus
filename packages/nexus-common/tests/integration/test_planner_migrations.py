"""Planner regression (final review): every migration rolls back cleanly and re-applies (release checklist)."""

import psycopg
import pytest
from testcontainers.postgres import PostgresContainer

from nexus_common.bootstrap import bootstrap_cluster
from nexus_common.db.migrate import MIGRATIONS_DIR, apply_all, dsn, rollback_last

pytestmark = pytest.mark.integration


def _public_tables(owner: str) -> set[str]:
    with psycopg.connect(dsn(owner)) as conn:
        rows = conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename <> 'schema_migrations'"
        ).fetchall()
    return {name for (name,) in rows}


def test_migrations_up_down_up() -> None:
    migrations = sorted(MIGRATIONS_DIR.glob("*.up.sql"))
    with PostgresContainer(
        "pgvector/pgvector:pg16", username="postgres", password="su", dbname="postgres", driver="psycopg"
    ) as c:
        su = c.get_connection_url()
        bootstrap_cluster(su, owner_password="owner")
        base = su.rsplit("@", 1)[1].rsplit("/", 1)[0]
        owner = f"postgresql+psycopg://nexus_owner:owner@{base}/nexus"

        apply_all(owner, app_role_password="app")
        tables = _public_tables(owner)
        assert len(tables) >= 40

        rolled = rollback_last(owner, n=len(migrations))
        assert len(rolled) == len(migrations)
        assert _public_tables(owner) == set()

        apply_all(owner, app_role_password="app")
        assert _public_tables(owner) == tables
