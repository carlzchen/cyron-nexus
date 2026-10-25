"""Integration fixtures for the graph service (shared pg/neo4j containers, local seed helpers)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from nexus_common import degrade
from nexus_common.auth import Principal, internal_principal
from nexus_common.context import task_context
from nexus_common.db import Repository, reset_engine, session_scope
from nexus_common.models import (
    Document,
    Entity,
    ExtractionRun,
    Fact,
    GraphEdge,
    Project,
    ProjectDocument,
    ProjectGroup,
    RegistryFact,
)
from nexus_common.resilience import reset_breakers
from nexus_common.resilience._redis import redis_client
from nexus_graph import repo
from nexus_graph.app import create_app
from nexus_graph.neo4j_store import reset_neo4j_store
from nexus_graph.service import types
from nexus_graph.tasks import build_project


def _dsn(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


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


class _RegistryFactRepo(Repository[RegistryFact]):
    model = RegistryFact


@pytest.fixture(scope="module", autouse=True)
def _fresh_engine(pg_urls: dict[str, str], neo4j_conf: dict[str, str], redis_url: str) -> Iterator[None]:
    del pg_urls, neo4j_conf, redis_url
    reset_engine()
    reset_neo4j_store()
    reset_breakers()
    yield
    reset_engine()
    reset_neo4j_store()
    reset_breakers()


@pytest.fixture(autouse=True)
def _reset_degrade(redis_url: str) -> None:
    del redis_url
    degrade.reset()
    reset_breakers()
    reset_neo4j_store()
    client = redis_client()
    keys = list(client.scan_iter("breaker:*"))
    if keys:
        client.delete(*keys)
    reset_breakers()


@dataclass
class Seed:
    pg_urls: dict[str, str]

    def org(self) -> uuid.UUID:
        org_id = uuid.uuid4()
        with psycopg.connect(_dsn(self.pg_urls["owner"]), autocommit=True) as connection:
            connection.execute(
                "INSERT INTO orgs(id,code,name,kind,created_by,updated_by) "
                "VALUES (%s,%s,'测试机构','broker','svc:test','svc:test')",
                (org_id, f"o-{org_id.hex[:10]}"),
            )
        return org_id

    def project(
        self, org_id: uuid.UUID, *, issuer_id: uuid.UUID | None = None, title: str = "发行人甲股份有限公司"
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
                issuer_entity_id=issuer_id,
            )
            return project.id

    def entity(
        self,
        org_id: uuid.UUID,
        kind: str,
        name: str,
        *,
        public: bool = True,
        uscc: str | None = None,
    ) -> uuid.UUID:
        scope = None if public else org_id
        with task_context(scope, "svc:test"), session_scope(scope) as session:
            entity = _EntityRepo(session).add(
                org_id=scope,
                kind=kind,
                name=name,
                uscc=uscc,
                person_scope_key=None,
            )
            return entity.id

    def entities(self, org_id: uuid.UUID, kind: str, count: int, *, prefix: str = "节点") -> list[uuid.UUID]:
        scope = None
        with task_context(scope, "svc:test"), session_scope(scope) as session:
            repo_ = _EntityRepo(session)
            ids: list[uuid.UUID] = []
            for index in range(count):
                entity = repo_.add(
                    org_id=scope,
                    kind=kind,
                    name=f"{prefix}{index}-{uuid.uuid4().hex[:6]}",
                    uscc=None,
                    person_scope_key=None,
                )
                ids.append(entity.id)
            return ids

    def document(self, org_id: uuid.UUID, project_id: uuid.UUID, *, public: bool = True) -> uuid.UUID:
        source = "sse" if public else "upload"
        scope = None if public else org_id
        with task_context(scope, "svc:test"), session_scope(scope) as session:
            document = _DocumentRepo(session).add(
                org_id=scope,
                source=source,
                doc_type="prospectus_filing" if public else "contract",
                title="招股说明书" if public else "合同",
                object_key=f"documents/{uuid.uuid4().hex}.pdf",
                sha256=uuid.uuid4().hex * 2,
                mime_type="application/pdf",
            )
            document_id = document.id
        with task_context(org_id, "svc:test"), session_scope(org_id) as session:
            _ProjectDocumentRepo(session).add(org_id=org_id, project_id=project_id, document_id=document_id)
        return document_id

    def fact(
        self,
        org_id: uuid.UUID,
        project_id: uuid.UUID,
        document_id: uuid.UUID,
        *,
        kind: str,
        subject: uuid.UUID | None,
        object_: uuid.UUID | None = None,
        payload: dict[str, Any] | None = None,
        public: bool = True,
        verify_status: str = "verified",
    ) -> uuid.UUID:
        with task_context(org_id, "svc:test"), session_scope(org_id) as session:
            run = _ExtractionRunRepo(session).add(
                org_id=org_id,
                project_id=project_id,
                document_id=document_id,
                fact_kind=kind,
                model="fake",
                prompt_version="v1",
                status="succeeded",
            )
            run_id = run.id
        scope = None if public else org_id
        with task_context(scope, "svc:test"), session_scope(scope) as session:
            fact = _FactRepo(session).add(
                org_id=scope,
                document_id=document_id,
                extraction_run_id=run_id,
                kind=kind,
                payload=payload or {},
                quote="测试引用",
                page_start=1,
                page_end=1,
                verify_status=verify_status,
                conflict=False,
                merge_key=f"{kind}:{uuid.uuid4().hex}",
                subject_entity_id=subject,
                object_entity_id=object_,
            )
            return fact.id

    def registry_fact(
        self,
        org_id: uuid.UUID,
        entity_id: uuid.UUID,
        *,
        fact_kind: str,
        payload: dict[str, Any],
        provider: str = "fixture",
        public: bool = True,
    ) -> uuid.UUID:
        scope = None if public else org_id
        now = datetime.now(UTC)
        with task_context(scope, "svc:test"), session_scope(scope) as session:
            row = _RegistryFactRepo(session).add(
                org_id=scope,
                entity_id=entity_id,
                provider=provider,
                fact_kind=fact_kind,
                payload=payload,
                raw_digest=uuid.uuid4().hex * 2,
                queried_at=now,
                valid_until=now + timedelta(days=30),
            )
            return row.id

    def delete_fact(self, org_id: uuid.UUID, fact_id: uuid.UUID, *, public: bool = True) -> None:
        scope = None if public else org_id
        with task_context(scope, "svc:test"), session_scope(scope) as session:
            session.execute(update(Fact).where(Fact.id == fact_id).values(is_deleted=1))

    def edge_row(self, org_id: uuid.UUID, edge_key: str) -> GraphEdge | None:
        with session_scope(org_id) as session:
            return session.scalars(
                select(GraphEdge).where(GraphEdge.edge_key == edge_key, GraphEdge.is_deleted == 0)
            ).first()

    def edge(
        self,
        org_id: uuid.UUID,
        *,
        src: uuid.UUID,
        dst: uuid.UUID,
        rel_type: str,
        props: dict[str, Any] | None = None,
        fact_ids: list[uuid.UUID] | None = None,
        public: bool = True,
        provider: str = "document",
        as_of: date | None = None,
    ) -> str:
        scope = None if public else org_id
        key = types.edge_key(scope, src, dst, rel_type)
        with task_context(scope, "svc:test"), session_scope(scope) as session:
            repo.upsert_edge(
                session,
                edge_key=key,
                src=src,
                dst=dst,
                rel_type=rel_type,
                strength=types.strength_for(rel_type),
                props=props or {},
                fact_ids=fact_ids or [],
                provider=provider,
                org_id=scope,
                as_of=as_of,
            )
        return key

    def star(
        self,
        org_id: uuid.UUID,
        *,
        center: uuid.UUID,
        leaves: list[uuid.UUID],
        rel_type: str = "HOLDS",
    ) -> list[str]:
        keys: list[str] = []
        with task_context(None, "svc:test"), session_scope(None) as session:
            for leaf in leaves:
                key = types.edge_key(None, center, leaf, rel_type)
                repo.upsert_edge(
                    session,
                    edge_key=key,
                    src=center,
                    dst=leaf,
                    rel_type=rel_type,
                    strength=types.strength_for(rel_type),
                    props={},
                    fact_ids=[],
                    provider="document",
                    org_id=None,
                    as_of=None,
                )
                keys.append(key)
        return keys

    def build(self, org_id: uuid.UUID, project_id: uuid.UUID) -> dict[str, Any]:
        return build_project.run(
            org_id=str(org_id),
            actor="svc:graph",
            project_id=str(project_id),
            run_no=1,
            trace_id="test-trace",
        )

    def edges(self, org_id: uuid.UUID, project_id: uuid.UUID) -> list[GraphEdge]:
        with session_scope(org_id) as session:
            facts = repo.project_facts(session, project_id)
            fact_ids = [fact.id for fact in facts]
            if not fact_ids:
                return []
            return list(
                session.scalars(
                    select(GraphEdge).where(
                        GraphEdge.is_deleted == 0,
                        GraphEdge.fact_ids.overlap(fact_ids),
                    )
                ).all()
            )

    def client(self, org_id: uuid.UUID) -> TestClient:
        principal = Principal(
            user_id=None,
            org_id=org_id,
            org_code="test",
            roles=frozenset(),
            group_codes=frozenset(),
            actor="svc:test",
        )
        application = create_app()
        application.dependency_overrides[internal_principal] = lambda: principal
        return TestClient(application)

    def headers(self) -> dict[str, str]:
        return {}


@pytest.fixture
def seed(pg_urls: dict[str, str]) -> Seed:
    return Seed(pg_urls)
