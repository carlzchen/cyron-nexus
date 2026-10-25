"""Integration fixtures for the rules service (shared pg container + respx for the graph service).

Every test gets its own org and project (``uuid4()``) so this module can run in parallel with the
other workers' suites (docs/dev-setup.md). The graph service is never called for real: respx
answers ``/internal/graph/paths`` and ``/internal/graph/neighbors``.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import httpx
import psycopg
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import select

from nexus_common.config import get_settings
from nexus_common.context import task_context
from nexus_common.db import Repository, reset_engine, session_scope
from nexus_common.models import (
    Document,
    Entity,
    ExtractionRun,
    Fact,
    Flag,
    Project,
    ProjectDocument,
    ProjectGroup,
    RuleRun,
)
from nexus_rules.app import create_app

#: Known service token for the internal calls made by TestClient (Settings reads this env var).
SERVICE_TOKEN = "t19-rules-integration-service-token"
os.environ["NEXUS_SERVICE_TOKEN"] = SERVICE_TOKEN
get_settings.cache_clear()


class _GroupRepo(Repository[ProjectGroup]):
    model = ProjectGroup


class _ProjectRepo(Repository[Project]):
    model = Project


class _DocumentRepo(Repository[Document]):
    model = Document


class _ProjectDocumentRepo(Repository[ProjectDocument]):
    model = ProjectDocument


class _EntityRepo(Repository[Entity]):
    model = Entity


class _ExtractionRunRepo(Repository[ExtractionRun]):
    model = ExtractionRun


class _FactRepo(Repository[Fact]):
    model = Fact


@pytest.fixture(scope="module", autouse=True)
def _fresh_engine(pg_urls: dict[str, str]) -> Iterator[None]:
    del pg_urls
    reset_engine()
    yield
    reset_engine()


def _dsn(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


@dataclass
class Seed:
    """Small, self-contained seeder: one org, one project, its documents and facts."""

    pg_urls: dict[str, str]

    def org(self) -> uuid.UUID:
        org_id = uuid.uuid4()
        with psycopg.connect(_dsn(self.pg_urls["owner"]), autocommit=True) as connection:
            connection.execute(
                "INSERT INTO orgs(id,code,name,kind,created_by,updated_by) "
                "VALUES (%s,%s,'规则测试机构','broker','svc:test','svc:test')",
                (org_id, f"o-{org_id.hex[:10]}"),
            )
        return org_id

    def entity(self, name: str, kind: str = "company") -> uuid.UUID:
        with task_context(None, "svc:test"), session_scope(None) as session:
            row = _EntityRepo(session).add(kind=kind, name=name)
            return row.id

    def project(
        self, org_id: uuid.UUID, issuer_entity_id: uuid.UUID, title: str = "发行人甲股份有限公司"
    ) -> uuid.UUID:
        with task_context(org_id, "svc:test"), session_scope(org_id) as session:
            group = _GroupRepo(session).add(org_id=org_id, code=f"g-{uuid.uuid4().hex[:10]}", name="项目组")
            project = _ProjectRepo(session).add(
                org_id=org_id,
                group_id=group.id,
                scenario="cn_ipo",
                issuer_key=f"sse:{uuid.uuid4().hex[:8]}",
                title=title,
                exchange="sse",
                board="star",
                issuer_entity_id=issuer_entity_id,
            )
            return project.id

    def document(self, org_id: uuid.UUID, project_id: uuid.UUID) -> uuid.UUID:
        with task_context(None, "svc:test"), session_scope(None) as session:
            document = _DocumentRepo(session).add(
                source="sse",
                doc_type="prospectus_filing",
                title="招股说明书",
                object_key=f"documents/{uuid.uuid4().hex}.pdf",
                sha256=uuid.uuid4().hex * 2,
                mime_type="application/pdf",
            )
            document_id = document.id
        with task_context(org_id, "svc:test"), session_scope(org_id) as session:
            _ProjectDocumentRepo(session).add(org_id=org_id, project_id=project_id, document_id=document_id)
        return document_id

    def extraction_run(self, org_id: uuid.UUID, project_id: uuid.UUID, document_id: uuid.UUID) -> uuid.UUID:
        with task_context(org_id, "svc:test"), session_scope(org_id) as session:
            run = _ExtractionRunRepo(session).add(
                org_id=org_id,
                project_id=project_id,
                document_id=document_id,
                fact_kind="shareholder",
                model="fake",
                prompt_version="v1",
            )
            return run.id

    def fact(
        self,
        *,
        document_id: uuid.UUID,
        extraction_run_id: uuid.UUID,
        kind: str,
        payload: dict[str, Any],
        subject_entity_id: uuid.UUID | None = None,
        object_entity_id: uuid.UUID | None = None,
        verify_status: str = "verified",
    ) -> uuid.UUID:
        with task_context(None, "svc:test"), session_scope(None) as session:
            row = _FactRepo(session).add(
                document_id=document_id,
                extraction_run_id=extraction_run_id,
                kind=kind,
                payload=payload,
                quote="招股说明书原文",
                page_start=1,
                page_end=1,
                verify_status=verify_status,
                merge_key=f"{kind}:{uuid.uuid4().hex[:8]}",
                org_id=None,
                subject_entity_id=subject_entity_id,
                object_entity_id=object_entity_id,
            )
            return row.id

    def flags(self, org_id: uuid.UUID, project_id: uuid.UUID) -> list[Flag]:
        with session_scope(org_id) as session:
            stmt = select(Flag).where(Flag.project_id == project_id).order_by(Flag.created_at)
            return list(session.execute(stmt).scalars().all())

    def rule_runs(self, org_id: uuid.UUID, project_id: uuid.UUID) -> list[RuleRun]:
        with session_scope(org_id) as session:
            stmt = select(RuleRun).where(RuleRun.project_id == project_id).order_by(RuleRun.started_at)
            return list(session.execute(stmt).scalars().all())

    def set_review_status(self, org_id: uuid.UUID, flag_id: uuid.UUID, status: str) -> None:
        with task_context(org_id, "user:reviewer"), session_scope(org_id) as session:
            row = session.get(Flag, flag_id)
            assert row is not None
            row.review_status = status


@pytest.fixture
def seed(pg_urls: dict[str, str]) -> Seed:
    return Seed(pg_urls)


@dataclass
class GraphCalls:
    """Mutable respx stub: the test sets what the graph service should answer."""

    router: respx.MockRouter
    paths: list[dict[str, Any]] = field(default_factory=list)
    neighbor_edges: list[dict[str, Any]] = field(default_factory=list)
    nodes: list[dict[str, Any]] = field(default_factory=list)
    backend: str = "neo4j"
    down: bool = False
    path_requests: list[dict[str, Any]] = field(default_factory=list)
    neighbor_requests: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        base = get_settings().graph_url.rstrip("/")
        self.router.post(f"{base}/internal/graph/neighbors").mock(side_effect=self._on_neighbors)
        self.router.post(f"{base}/internal/graph/paths").mock(side_effect=self._on_paths)

    def _on_neighbors(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("graph service unavailable")
        self.neighbor_requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={"edges": self.neighbor_edges, "nodes": self.nodes, "backend": self.backend},
        )

    def _on_paths(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("graph service unavailable")
        self.path_requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={"paths": self.paths, "backend": self.backend, "truncated": False},
        )


@pytest.fixture
def graph() -> Iterator[GraphCalls]:
    with respx.mock(assert_all_called=False) as router:
        yield GraphCalls(router=router)


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app())
