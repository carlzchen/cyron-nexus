"""Planner regression (final review, first `make up`): .cypher comments containing ';' broke bootstrap."""

from pathlib import Path

from nexus_common.bootstrap import cypher_statements

ROOT = Path(__file__).resolve().parents[4]


def test_comment_with_semicolon_is_not_a_statement() -> None:
    text = "// Idempotent; applied by bootstrap.\nCREATE INDEX a IF NOT EXISTS FOR (n:A) ON (n.x);\n"
    assert cypher_statements(text) == ["CREATE INDEX a IF NOT EXISTS FOR (n:A) ON (n.x)"]


def test_repo_constraint_file_yields_only_cypher_statements() -> None:
    for f in sorted((ROOT / "db/neo4j").glob("*.cypher")):
        statements = cypher_statements(f.read_text(encoding="utf-8"))
        assert statements
        assert all(stmt.split()[0] in {"CREATE", "DROP"} for stmt in statements), f


def test_presigned_urls_use_the_public_endpoint(monkeypatch) -> None:
    """Final review: presigned URLs pointed at the container-internal minio:9000."""
    from datetime import timedelta

    from nexus_common import storage
    from nexus_common.config import get_settings

    monkeypatch.setenv("NEXUS_MINIO_ENDPOINT", "minio:9000")
    monkeypatch.setenv("NEXUS_MINIO_PUBLIC_ENDPOINT", "127.0.0.1:9000")
    get_settings.cache_clear()
    try:
        url = storage.presigned_get("docs-public", "a/b.pdf", ttl=timedelta(minutes=1))
    finally:
        get_settings.cache_clear()
    assert url.startswith("http://127.0.0.1:9000/docs-public/a/b.pdf?")
    assert "X-Amz-Signature=" in url
