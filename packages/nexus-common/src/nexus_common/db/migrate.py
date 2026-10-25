"""Apply db/migrations/*.up.sql in order using the owner URL; records applied files in schema_migrations.
Planner-owned. Usage: `uv run python -m nexus_common.db.migrate [--down N]`.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

import psycopg

from nexus_common.config import get_settings

MIGRATIONS_DIR = Path(__file__).resolve().parents[5] / "db" / "migrations"
_NAME = re.compile(r"^(\d{4})_[a-z0-9_]+\.up\.sql$")


def _dsn(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


def apply_all(
    owner_url: str, migrations_dir: Path = MIGRATIONS_DIR, app_role_password: str | None = None
) -> list[str]:
    """Apply pending migrations. If app_role_password is given, (re)create role nexus_app with DML grants."""
    applied: list[str] = []
    with psycopg.connect(_dsn(owner_url), autocommit=True) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations (name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        done = {r[0] for r in conn.execute("SELECT name FROM schema_migrations")}
        for f in sorted(p for p in migrations_dir.iterdir() if _NAME.match(p.name)):
            if f.name in done:
                continue
            with conn.transaction():
                conn.execute(f.read_text(encoding="utf-8"))  # type: ignore[call-overload]
                conn.execute("INSERT INTO schema_migrations(name) VALUES (%s)", (f.name,))
            applied.append(f.name)
        if app_role_password is not None:
            exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = 'nexus_app'").fetchone()
            if not exists:
                conn.execute(f"CREATE ROLE nexus_app LOGIN PASSWORD '{app_role_password}'")
            conn.execute("GRANT USAGE ON SCHEMA public TO nexus_app")
            conn.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO nexus_app")
            conn.execute("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO nexus_app")
            conn.execute(
                "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO nexus_app"
            )
    return applied


def rollback_last(owner_url: str, n: int = 1, migrations_dir: Path = MIGRATIONS_DIR) -> list[str]:
    rolled: list[str] = []
    with psycopg.connect(_dsn(owner_url), autocommit=True) as conn:
        names = [
            r[0] for r in conn.execute("SELECT name FROM schema_migrations ORDER BY name DESC LIMIT %s", (n,))
        ]
        for name in names:
            down = migrations_dir / name.replace(".up.sql", ".down.sql")
            with conn.transaction():
                conn.execute(down.read_text(encoding="utf-8"))  # type: ignore[call-overload]
                conn.execute("DELETE FROM schema_migrations WHERE name = %s", (name,))
            rolled.append(name)
    return rolled


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--down", type=int, default=0)
    ap.add_argument("--app-password", default=None)
    a = ap.parse_args()
    s = get_settings()
    if a.down:
        print("rolled back:", rollback_last(s.database_owner_url, a.down))
    else:
        print("applied:", apply_all(s.database_owner_url, app_role_password=a.app_password))


if __name__ == "__main__":
    main()
