"""One-shot environment bootstrap (compose service `migrate`, `make bootstrap`). Planner-owned. Idempotent.

1. cluster: roles nexus_owner (LOGIN CREATEROLE, not superuser) and optional langfuse; databases; extensions
2. migrations as nexus_owner (+ nexus_app role/password)
3. LangGraph checkpoint tables in schema `langgraph` (if langgraph-checkpoint-postgres is installed)
4. rule sets: contracts/rulesets/*.yaml -> rule_sets (schema-validated; same code+version with different sha -> error)
5. Neo4j constraints: db/neo4j/*.cypher
6. MinIO buckets: docs-public, page-images, langfuse

Only this process ever receives the superuser / owner URLs.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import psycopg
import yaml
from jsonschema import Draft202012Validator
from psycopg import sql

from nexus_common.config import get_settings
from nexus_common.db.migrate import apply_all, dsn

REPO = Path(__file__).resolve().parents[4]


def bootstrap_cluster(superuser_url: str, owner_password: str, langfuse_password: str | None = None) -> None:
    with psycopg.connect(dsn(superuser_url), autocommit=True) as c:
        roles = [("nexus_owner", owner_password)] + (
            [("langfuse", langfuse_password)] if langfuse_password else []
        )
        for role, pw in roles:
            exists = c.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
            verb = "ALTER" if exists else "CREATE"
            extra = " CREATEROLE" if role == "nexus_owner" else ""
            c.execute(
                sql.SQL("{} ROLE {} LOGIN NOSUPERUSER NOBYPASSRLS{} PASSWORD {}").format(
                    sql.SQL(verb), sql.Identifier(role), sql.SQL(extra), sql.Literal(pw)
                )
            )
        for db, owner in [("nexus", "nexus_owner")] + (
            [("langfuse", "langfuse")] if langfuse_password else []
        ):
            if not c.execute("SELECT 1 FROM pg_database WHERE datname = %s", (db,)).fetchone():
                c.execute(
                    sql.SQL("CREATE DATABASE {} OWNER {}").format(sql.Identifier(db), sql.Identifier(owner))
                )
    nexus_url = dsn(superuser_url).rsplit("/", 1)[0] + "/nexus"
    with psycopg.connect(nexus_url, autocommit=True) as c:
        c.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto")
        c.execute("CREATE EXTENSION IF NOT EXISTS vector")
        c.execute("ALTER SCHEMA public OWNER TO nexus_owner")


def setup_langgraph(owner_url: str) -> bool:
    try:
        from langgraph.checkpoint.postgres import PostgresSaver  # type: ignore[import-not-found]
    except ImportError:
        return False
    conn_str = dsn(owner_url) + ("&" if "?" in owner_url else "?") + "options=-csearch_path%3Dlanggraph"
    with PostgresSaver.from_conn_string(conn_str) as saver:
        saver.setup()
    return True


def load_rulesets(owner_url: str, actor: str = "svc:bootstrap") -> list[str]:
    schema = json.loads((REPO / "contracts/types/ruleset.schema.json").read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema)
    loaded: list[str] = []
    with psycopg.connect(dsn(owner_url), autocommit=True) as c:
        for f in sorted((REPO / "contracts/rulesets").glob("*.yaml")):
            text = f.read_text(encoding="utf-8")
            data = yaml.safe_load(text)
            validator.validate(data)
            sha = hashlib.sha256(text.encode()).hexdigest()
            row = c.execute(
                "SELECT sha256 FROM rule_sets WHERE code=%s AND version=%s AND is_deleted=0",
                (data["code"], data["version"]),
            ).fetchone()
            if row and row[0] != sha:
                raise RuntimeError(
                    f"{f.name}: {data['code']} {data['version']} changed without a version bump"
                )
            if row:
                continue
            with c.transaction():
                c.execute("UPDATE rule_sets SET is_active=false WHERE code=%s AND is_active", (data["code"],))
                c.execute(
                    "INSERT INTO rule_sets(code,version,definition,sha256,is_active,created_by,updated_by) "
                    "VALUES (%s,%s,%s,%s,true,%s,%s)",
                    (data["code"], data["version"], text, sha, actor, actor),
                )
            loaded.append(f"{data['code']}@{data['version']}")
    return loaded


def neo4j_constraints() -> int:
    from neo4j import GraphDatabase

    s = get_settings()
    n = 0
    with GraphDatabase.driver(s.neo4j_uri, auth=(s.neo4j_user, s.neo4j_password.get_secret_value())) as d:
        for f in sorted((REPO / "db/neo4j").glob("*.cypher")):
            for stmt in cypher_statements(f.read_text(encoding="utf-8")):
                d.execute_query(stmt)
                n += 1
    return n


def cypher_statements(text: str) -> list[str]:
    """Split a .cypher file into statements. Comments go first: a comment may itself contain ';'."""
    code = "\n".join(ln for ln in text.splitlines() if not ln.strip().startswith("//"))
    return [stmt.strip() for stmt in code.split(";") if stmt.strip()]


def minio_buckets(names: tuple[str, ...] = ("docs-public", "page-images", "langfuse")) -> None:
    from minio import Minio

    s = get_settings()
    m = Minio(
        s.minio_endpoint, s.minio_access_key, s.minio_secret_key.get_secret_value(), secure=s.minio_secure
    )
    for b in names:
        if not m.bucket_exists(b):
            m.make_bucket(b)


def main() -> None:
    from nexus_agent.templates.seed import seed_builtin_templates

    s = get_settings()
    bootstrap_cluster(
        s.database_superuser_url,
        s.owner_db_password.get_secret_value(),
        s.langfuse_db_password.get_secret_value() or None,
    )
    print("migrations:", apply_all(s.database_owner_url, s.app_db_password.get_secret_value()))
    print("langgraph:", setup_langgraph(s.database_owner_url))
    print("rulesets:", load_rulesets(s.database_owner_url))
    print("templates:", seed_builtin_templates())
    print("neo4j statements:", neo4j_constraints())
    minio_buckets()
    print("bootstrap done")


if __name__ == "__main__":
    main()
