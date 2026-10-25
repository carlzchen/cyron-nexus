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
