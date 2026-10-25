"""Apply db/migrations/*.up.sql in order as the (non-superuser) owner role. Planner-owned.

Before applying, ensure role nexus_app exists and has the given password (created or ALTERed every time).
Usage: `python -m nexus_common.db.migrate` (normally invoked by nexus_common.bootstrap).
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

import psycopg
from psycopg import sql

from nexus_common.config import get_settings

MIGRATIONS_DIR = Path(__file__).resolve().parents[5] / "db" / "migrations"
_NAME = re.compile(r"^(\d{4})_[a-z0-9_]+\.up\.sql$")


def dsn(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


def ensure_app_role(conn: psycopg.Connection, password: str) -> None:
    exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = 'nexus_app'").fetchone()
    # CREATE defaults to NOSUPERUSER NOBYPASSRLS; ALTER only touches the password (a non-superuser owner may not
    # restate superuser attributes).
    stmt = "ALTER ROLE nexus_app PASSWORD {}" if exists else "CREATE ROLE nexus_app LOGIN PASSWORD {}"
    conn.execute(sql.SQL(stmt).format(sql.Literal(password)))


def apply_all(owner_url: str, app_role_password: str, migrations_dir: Path = MIGRATIONS_DIR) -> list[str]:
    applied: list[str] = []
    with psycopg.connect(dsn(owner_url), autocommit=True) as conn:
        ensure_app_role(conn, app_role_password)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        done = {r[0] for r in conn.execute("SELECT name FROM schema_migrations")}
        for f in sorted(p for p in migrations_dir.iterdir() if _NAME.match(p.name)):
            if f.name in done:
                continue
            with conn.transaction():
                conn.execute(f.read_text(encoding="utf-8"))  # type: ignore[call-overload]
                conn.execute("INSERT INTO schema_migrations(name) VALUES (%s)", (f.name,))
            applied.append(f.name)
    return applied


def rollback_last(owner_url: str, n: int = 1, migrations_dir: Path = MIGRATIONS_DIR) -> list[str]:
    rolled: list[str] = []
    with psycopg.connect(dsn(owner_url), autocommit=True) as conn:
        q = "SELECT name FROM schema_migrations ORDER BY name DESC LIMIT %s"
        for (name,) in conn.execute(q, (n,)).fetchall():
            down = migrations_dir / name.replace(".up.sql", ".down.sql")
            with conn.transaction():
                conn.execute(down.read_text(encoding="utf-8"))  # type: ignore[call-overload]
                conn.execute("DELETE FROM schema_migrations WHERE name = %s", (name,))
            rolled.append(name)
    return rolled


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--down", type=int, default=0)
    a = ap.parse_args()
    s = get_settings()
    if a.down:
        print("rolled back:", rollback_last(s.database_owner_url, a.down))
    else:
        print("applied:", apply_all(s.database_owner_url, s.app_db_password.get_secret_value()))


if __name__ == "__main__":
    main()
