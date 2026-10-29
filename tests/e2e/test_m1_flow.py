"""M1 end-to-end smoke tests (plan.md T28, acceptance AC1/AC2).

AC1 drives the *real* pipeline for one project - ingest (SSE mocked with respx) -> parse (real
PyMuPDF, real MinIO, model_server mocked) -> extract (FakeLLM) -> resolve -> enrich -> graph
(real Neo4j, PG snapshot too) -> rules (rules and graph HTTP via in-process ASGI clients) - and
asserts the project reaches ``reviewing`` with CN-01, CN-04 and CN-09 hits and rule coverage.

AC2 runs ``scripts/demo/seed.py`` as a user would and checks the demo tenant, project group, users
and the printed ``make dev-token`` commands; the second run proves it is idempotent.

Only the process boundary is faked: Celery (``run_step`` calls the task bodies directly) and the
external dependencies (exchange, model_server, LLM). All state goes through the real services.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any, cast

import httpx
import psycopg
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import select

from nexus_agent import graph_flow
from nexus_agent.tasks import run_project
from nexus_common import degrade
from nexus_common.auth import Principal, internal_principal
from nexus_common.bootstrap import setup_langgraph
from nexus_common.config import get_settings
from nexus_common.db import Repository, reset_engine, session_scope
from nexus_common.llm.testing import FakeLLM
from nexus_common.models import (
    Document,
    Fact,
    Flag,
    Project,
    ProjectDocument,
    ProjectGroup,
    ProjectRun,
    RuleRun,
)
from nexus_common.resilience import reset_breakers
from nexus_common.resilience._redis import redis_client, reset_clients
from nexus_extract_worker.tasks import extract_document, resolve_project
from nexus_graph.app import create_app as create_graph_app
from nexus_graph.neo4j_store import reset_neo4j_store
from nexus_graph.tasks import build_project
from nexus_ingest.adapters.sse import SSE_API, SSE_STATIC, SSE_STOCK_PREFIX
from nexus_ingest.tasks import collect_project
from nexus_parse_worker.service import parsers
from nexus_parse_worker.tasks import parse_document
from nexus_registry.tasks import enrich_project
from nexus_rules.app import create_app as create_rules_app
from nexus_rules.routers import runs as rules_runs

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[2]
SEED_SCRIPT = REPO_ROOT / "scripts" / "demo" / "seed.py"
MINIO_IMAGE = os.environ.get("NEXUS_TEST_MINIO_IMAGE", "pgsty/minio:latest")

DEMO_ORG = "demo-broker"
DEMO_GROUP = "demo-ipo"
DEMO_SUBS = ("demo-analyst", "demo-reviewer")

#: Task names from contracts/tasks.yaml -> real Celery task bodies.
STEP_TASKS = {
    "ingest.collect_project": collect_project,
    "parse.parse_document": parse_document,
    "extract.extract_document": extract_document,
    "extract.resolve_project": resolve_project,
    "registry.enrich_project": enrich_project,
    "graph.build_project": build_project,
}


def _load_module(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


DEMO = _load_module("nexus_demo_documents", REPO_ROOT / "scripts" / "demo" / "documents.py")


# --------------------------------------------------------------------------- containers


@pytest.fixture(scope="module")
def minio_config() -> Iterator[dict[str, str]]:
    from testcontainers.community.minio import MinioContainer

    with MinioContainer(image=MINIO_IMAGE) as container:
        yield container.get_config()


@pytest.fixture(scope="module", autouse=True)
def _langgraph_schema(pg_urls: dict[str, str]) -> Iterator[None]:
    assert setup_langgraph(pg_urls["owner"]) is True
    reset_engine()
    yield
    reset_engine()


@pytest.fixture
def runtime(
    pg_urls: dict[str, str],
    minio_config: dict[str, str],
    redis_url: str,
    neo4j_conf: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """Point every client at this suite's containers and reset process-level singletons."""
    del pg_urls, neo4j_conf
    for key, value in (
        ("NEXUS_MINIO_ENDPOINT", minio_config["endpoint"]),
        ("NEXUS_MINIO_ACCESS_KEY", minio_config["access_key"]),
        ("NEXUS_MINIO_SECRET_KEY", minio_config["secret_key"]),
    ):
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("NEXUS_MINIO_SECURE", "false")
    get_settings.cache_clear()
    _reset_runtime()
    yield
    _reset_runtime()
    get_settings.cache_clear()


def _reset_runtime() -> None:
    reset_engine()
    reset_neo4j_store()
    reset_clients()
    reset_breakers()
    degrade.reset()
    client = redis_client()
    keys = list(client.scan_iter("breaker:*"))
    if keys:
        client.delete(*keys)
    reset_breakers()


# --------------------------------------------------------------------------- project seeding


def _dsn(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


class _GroupRepo(Repository[ProjectGroup]):
    model = ProjectGroup


class _ProjectRepo(Repository[Project]):
    model = Project


class _RunRepo(Repository[ProjectRun]):
    model = ProjectRun


def _seed_project(pg_urls: dict[str, str]) -> tuple[uuid.UUID, uuid.UUID]:
    """A project owned by a fresh org, ready for its first run (status created, run 1 active)."""
    org_id = uuid.uuid4()
    with psycopg.connect(_dsn(pg_urls["owner"]), autocommit=True) as connection:
        connection.execute(
            "INSERT INTO orgs(id,code,name,kind,created_by,updated_by) "
            "VALUES (%s,%s,'端到端演示机构','broker','svc:test','svc:test')",
            (org_id, f"o-{org_id.hex[:10]}"),
        )
    suffix = uuid.uuid4().hex[:8]
    with session_scope(org_id) as session:
        group = _GroupRepo(session).add(org_id=org_id, code=f"g-{suffix}", name="IPO 演示组")
        project = _ProjectRepo(session).add(
            org_id=org_id,
            group_id=group.id,
            scenario="cn_ipo",
            issuer_key=f"sse:SH-{suffix}",
            external_ref=f"SH-{suffix}",
            exchange="sse",
            board="star",
            title=DEMO.ISSUER,
            status="created",
            current_run_no=1,
        )
        _RunRepo(session).add(org_id=org_id, project_id=project.id, run_no=1, status="running")
        return org_id, project.id


def _rows(org_id: uuid.UUID, project_id: uuid.UUID) -> tuple[Project, ProjectRun, list[Flag], list[RuleRun]]:
    with session_scope(org_id) as session:
        project = session.get(Project, project_id)
        assert project is not None
        run = session.execute(select(ProjectRun).where(ProjectRun.project_id == project_id)).scalar_one()
        flags = list(
            session.scalars(select(Flag).where(Flag.project_id == project_id, Flag.is_deleted == 0)).all()
        )
        rule_runs = list(
            session.scalars(
                select(RuleRun).where(RuleRun.project_id == project_id, RuleRun.is_deleted == 0)
            ).all()
        )
        return project, run, flags, rule_runs


# --------------------------------------------------------------------------- external boundaries


def _listing(files: list[dict[str, Any]]) -> dict[str, Any]:
    """SSE ``GP_COMMON_FILE_SEARCH`` response in the real recorded shape (T29)."""
    return {
        "pageHelp": {
            "pageNo": 1,
            "pageSize": 100,
            "total": len(files),
            "data": [
                {
                    "auditId": "demo",
                    "fileId": f"file-{index}",
                    "fileName": f"demo-{index}.pdf",
                    "fileTitle": item["title"],
                    "fileType": "",
                    "fileUpdTime": item["published_at"].replace("-", "") + "000000",
                    "filePath": item["path"],
                    "marketType": 1,
                }
                for index, item in enumerate(files)
            ],
        }
    }


def _mock_exchange() -> None:
    files = DEMO.sse_files()
    contents = DEMO.pdf_contents()

    def list_handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("sqlId") == "GP_COMMON_FILE_SEARCH":
            return httpx.Response(200, json=_listing(files))
        return httpx.Response(404, json={"error": "unexpected SSE request"})

    def download_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith(SSE_STOCK_PREFIX):
            path = path[len(SSE_STOCK_PREFIX) :]
        return httpx.Response(200, content=contents[path])

    respx.get(SSE_API).mock(side_effect=list_handler)
    respx.get(url__regex=re.escape(SSE_STATIC) + r"/.*").mock(side_effect=download_handler)


def _mock_registry() -> None:
    """Registry enrichment runs in-process here; the GLEIF layer must not reach the network.

    The synthetic issuer has no USCC, so the chain skips qcc/tianyancha/akshare (no key or no
    registration code) and falls through to GLEIF by name. An empty result set keeps the run on the
    fixture data path while still exercising the real lookup, persistence and degradation code.
    """
    respx.get(url__regex=re.escape("https://api.gleif.org/api/v1/lei-records") + r".*").mock(
        return_value=httpx.Response(200, json={"data": []})
    )


def _embed_url() -> str:
    return f"{get_settings().model_server_url.rstrip('/')}/embed"


def _embed_ok(request: httpx.Request) -> httpx.Response:
    payload = json.loads(request.content.decode())
    vectors = []
    for index, _ in enumerate(payload["texts"]):
        vector = [0.0] * 1024
        vector[index % 1024] = 1.0
        vectors.append(vector)
    return httpx.Response(200, json={"model": "bge-m3", "dim": 1024, "vectors": vectors})


def _raise_parser(*_args: object, **_kwargs: object) -> list[parsers.ParsedPage]:
    raise RuntimeError("MinerU/Docling are not part of the e2e path; PyMuPDF is used")


def _real_step(name: str, kwargs: dict[str, Any], timeout_s: int) -> dict[str, Any]:
    """Celery stand-in: call the real task body synchronously (no broker in this test)."""
    del timeout_s
    return STEP_TASKS[name].run(**kwargs)


def _install_real_steps(monkeypatch: pytest.MonkeyPatch, org_id: uuid.UUID) -> None:
    """Wire the agent to the real task bodies and the real rules/graph services in-process."""
    principal = Principal(
        user_id=None,
        org_id=org_id,
        org_code="e2e-demo",
        roles=frozenset(),
        group_codes=frozenset(),
        actor="svc:e2e",
    )
    graph_app = create_graph_app()
    graph_app.dependency_overrides[internal_principal] = lambda: principal
    rules_app = create_rules_app()
    rules_app.dependency_overrides[internal_principal] = lambda: principal

    def http_client(name: str, base_url: str = "", read_timeout_s: float | None = None) -> httpx.Client:
        del base_url, read_timeout_s
        # TestClient is an httpx.Client at runtime but starlette's stubs do not advertise it.
        if name == "graph":
            return cast(httpx.Client, TestClient(graph_app, base_url="http://graph"))
        if name == "rules":
            return cast(httpx.Client, TestClient(rules_app, base_url="http://rules"))
        raise AssertionError(f"unexpected internal dependency in the e2e run: {name!r}")

    monkeypatch.setattr(graph_flow, "run_step", _real_step)
    monkeypatch.setattr(graph_flow, "client", http_client)
    monkeypatch.setattr(rules_runs, "client", http_client)
    monkeypatch.setattr(parsers, "_parse_with_mineru", _raise_parser)
    monkeypatch.setattr(parsers, "_parse_with_docling", _raise_parser)


# --------------------------------------------------------------------------- AC1


@respx.mock
def test_ac1_full_pipeline_reaches_reviewing_with_cn_flags(
    runtime: None, pg_urls: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    del runtime
    org_id, project_id = _seed_project(pg_urls)
    _mock_exchange()
    _mock_registry()
    respx.post(_embed_url()).mock(side_effect=_embed_ok)
    _install_real_steps(monkeypatch, org_id)

    with FakeLLM.installed() as fake:
        DEMO.register_fake_llm(fake)
        result = run_project.run(
            org_id=str(org_id),
            actor="svc:e2e",
            project_id=str(project_id),
            run_no=1,
            trace_id=uuid.uuid4().hex,
        )

    assert result == {"final_status": "reviewing", "interrupted": True}

    project, run, flags, rule_runs = _rows(org_id, project_id)
    assert project.status == "reviewing"
    assert project.completeness == "complete"
    assert run.status == "interrupted"
    assert project.issuer_entity_id is not None

    # Two synthetic files were ingested and parsed; verified facts feed the graph and rules.
    with session_scope(org_id) as session:
        documents = list(
            session.scalars(
                select(Document)
                .join(ProjectDocument, ProjectDocument.document_id == Document.id)
                .where(ProjectDocument.project_id == project_id, ProjectDocument.is_deleted == 0)
            ).all()
        )
        facts = list(
            session.scalars(
                select(Fact)
                .join(ProjectDocument, ProjectDocument.document_id == Fact.document_id)
                .where(ProjectDocument.project_id == project_id, Fact.is_deleted == 0)
            ).all()
        )
    assert {document.doc_type for document in documents} == {"prospectus_filing", "inquiry_response"}
    assert all(document.parse_status == "parsed" for document in documents)
    assert facts
    assert all(fact.verify_status == "verified" for fact in facts)

    hits: dict[str, list[Flag]] = {}
    for flag in flags:
        if flag.outcome == "hit" and flag.review_status == "open":
            hits.setdefault(flag.rule_id, []).append(flag)
    for rule_id in ("CN-01", "CN-04", "CN-09"):
        assert hits.get(rule_id), f"{rule_id} has no hit flag"
        assert all(flag.severity in {"high", "medium", "low", "info"} for flag in hits[rule_id])

    # Path-based hits carry the graph path, fact/overlap hits are direct.
    assert all(flag.path for flag in hits["CN-01"])

    succeeded = [row for row in rule_runs if row.status == "succeeded"]
    assert succeeded, "no succeeded rule run"
    coverage = max(succeeded, key=lambda row: row.started_at).coverage
    assert isinstance(coverage, list)
    assert coverage
    by_rule = {entry["rule_id"]: entry for entry in coverage}
    for rule_id in ("CN-01", "CN-04", "CN-09"):
        assert rule_id in by_rule
        assert by_rule[rule_id]["hits"] >= 1
        assert by_rule[rule_id]["targets"] >= 1

    # The FakeLLM really was used for both extraction passes.
    assert any(call["purpose"] == "extract" for call in fake.calls)


# --------------------------------------------------------------------------- AC2 / seed


def _run_seed(pg_urls: dict[str, str]) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "NEXUS_DATABASE_OWNER_URL": pg_urls["owner"],
        "NEXUS_ENV": "test",
    }
    return subprocess.run(
        [sys.executable, str(SEED_SCRIPT)],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _seed_snapshot(pg_urls: dict[str, str]) -> dict[str, Any]:
    with psycopg.connect(_dsn(pg_urls["owner"]), autocommit=True) as connection:
        orgs = connection.execute(
            "SELECT id FROM orgs WHERE code = %s AND is_deleted = 0", (DEMO_ORG,)
        ).fetchall()
        assert len(orgs) == 1
        org_id = orgs[0][0]
        # project_groups/users/project_group_members are RLS-protected: bind the org like the app does.
        connection.execute("SELECT set_config('app.org_id', %s, false)", (str(org_id),))
        groups = connection.execute(
            "SELECT id FROM project_groups WHERE org_id = %s AND code = %s AND is_deleted = 0",
            (org_id, DEMO_GROUP),
        ).fetchall()
        users = connection.execute(
            "SELECT keycloak_sub, email FROM users WHERE org_id = %s AND is_deleted = 0 "
            "AND keycloak_sub = ANY(%s) ORDER BY keycloak_sub",
            (org_id, list(DEMO_SUBS)),
        ).fetchall()
        members = connection.execute(
            "SELECT count(*) FROM project_group_members WHERE org_id = %s AND is_deleted = 0",
            (org_id,),
        ).fetchone()
    return {
        "org": org_id,
        "groups": [row[0] for row in groups],
        "users": [row[0] for row in users],
        "emails": [row[1] for row in users],
        "members": members[0] if members else 0,
    }


def test_ac2_seed_creates_demo_tenant_and_prints_token_commands(pg_urls: dict[str, str]) -> None:
    completed = _run_seed(pg_urls)

    assert completed.returncode == 0, completed.stderr
    output = completed.stdout
    assert DEMO_ORG in output
    assert DEMO_GROUP in output
    assert "make dev-token" in output
    assert f"ORG={DEMO_ORG}" in output
    for sub in DEMO_SUBS:
        assert f"SUB={sub}" in output
    assert "ROLES=analyst" in output
    assert "ROLES=reviewer" in output

    snapshot = _seed_snapshot(pg_urls)
    assert len(snapshot["groups"]) == 1, (output, completed.stderr)
    assert snapshot["users"] == list(DEMO_SUBS)
    assert snapshot["emails"] == ["analyst@demo.nexus", "reviewer@demo.nexus"]
    assert snapshot["members"] == 2


def test_edge_seed_rerun_is_idempotent(pg_urls: dict[str, str]) -> None:
    first = _run_seed(pg_urls)
    assert first.returncode == 0, first.stderr
    before = _seed_snapshot(pg_urls)

    second = _run_seed(pg_urls)
    assert second.returncode == 0, second.stderr
    after = _seed_snapshot(pg_urls)

    assert after == before
