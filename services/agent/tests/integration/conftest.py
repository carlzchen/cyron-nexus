"""Integration fixtures for the agent service (shared Postgres container + langgraph schema).

Every test creates its own org/project with ``uuid4()`` so this suite can run next to the other
workers' suites. The LangGraph checkpoint tables are created once per module with the owner role;
the agent itself connects as the app role with ``search_path=langgraph``.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select, update

from nexus_agent.app import create_app
from nexus_common.auth import PRINCIPAL_HEADER, SERVICE_TOKEN_HEADER, Principal, encode_principal_header
from nexus_common.bootstrap import setup_langgraph
from nexus_common.config import get_settings
from nexus_common.context import task_context
from nexus_common.db import Repository, reset_engine, session_scope
from nexus_common.models import (
    Document,
    Entity,
    EntityCandidate,
    ExtractionRun,
    Fact,
    Flag,
    Project,
    ProjectDocument,
    ProjectGroup,
    ProjectRun,
    RuleRun,
    RuleSet,
    User,
)

SERVICE_TOKEN = "t20-agent-integration-service-token"
os.environ.setdefault("NEXUS_ENV", "test")
get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _service_token() -> Iterator[None]:
    """Use this suite's service token without clobbering another service's env for the whole run."""
    settings = get_settings()
    previous = settings.service_token
    settings.service_token = SecretStr(SERVICE_TOKEN)
    try:
        yield
    finally:
        settings.service_token = previous


def _dsn(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


class _GroupRepo(Repository[ProjectGroup]):
    model = ProjectGroup


class _ProjectRepo(Repository[Project]):
    model = Project


class _RunRepo(Repository[ProjectRun]):
    model = ProjectRun


class _DocumentRepo(Repository[Document]):
    model = Document


class _ProjectDocumentRepo(Repository[ProjectDocument]):
    model = ProjectDocument


class _ExtractionRunRepo(Repository[ExtractionRun]):
    model = ExtractionRun


class _FactRepo(Repository[Fact]):
    model = Fact


class _EntityRepo(Repository[Entity]):
    model = Entity


class _CandidateRepo(Repository[EntityCandidate]):
    model = EntityCandidate


class _RuleRunRepo(Repository[RuleRun]):
    model = RuleRun


class _FlagRepo(Repository[Flag]):
    model = Flag


class _UserRepo(Repository[User]):
    model = User


@pytest.fixture(scope="module", autouse=True)
def _langgraph_schema(pg_urls: dict[str, str]) -> Iterator[None]:
    assert setup_langgraph(pg_urls["owner"]) is True
    reset_engine()
    yield
    reset_engine()


@dataclass
class Seed:
    """Self-contained seeder: orgs, users, projects, runs, documents, flags and candidates."""

    pg_urls: dict[str, str]

    def org(self) -> uuid.UUID:
        org_id = uuid.uuid4()
        with psycopg.connect(_dsn(self.pg_urls["owner"]), autocommit=True) as connection:
            connection.execute(
                "INSERT INTO orgs(id,code,name,kind,created_by,updated_by) "
                "VALUES (%s,%s,'智能体测试机构','broker','svc:test','svc:test')",
                (org_id, f"o-{org_id.hex[:10]}"),
            )
        return org_id

    def user(self, org_id: uuid.UUID, *, sub: str = "") -> uuid.UUID:
        with task_context(org_id, "svc:test"), session_scope(org_id) as session:
            user = _UserRepo(session).add(
                org_id=org_id,
                keycloak_sub=sub or f"user-{uuid.uuid4().hex[:12]}",
                display_name="复核人",
                email=f"{uuid.uuid4().hex[:10]}@example.test",
            )
            return user.id

    def project(
        self,
        org_id: uuid.UUID,
        *,
        status: str = "created",
        current_run_no: int = 0,
        scenario: str = "cn_ipo",
    ) -> uuid.UUID:
        with task_context(org_id, "svc:test"), session_scope(org_id) as session:
            group = _GroupRepo(session).add(
                org_id=org_id,
                code=f"g-{uuid.uuid4().hex[:10]}",
                name="智能体测试项目组",
            )
            project = _ProjectRepo(session).add(
                org_id=org_id,
                group_id=group.id,
                scenario=scenario,
                issuer_key=f"sse:{uuid.uuid4().hex[:8]}",
                title="发行人智能体股份有限公司",
                exchange="sse" if scenario == "cn_ipo" else None,
                board="star" if scenario == "cn_ipo" else None,
                status=status,
                current_run_no=current_run_no,
            )
            return project.id

    def run(
        self,
        org_id: uuid.UUID,
        project_id: uuid.UUID,
        *,
        run_no: int = 1,
        status: str = "running",
    ) -> uuid.UUID:
        with task_context(org_id, "svc:test"), session_scope(org_id) as session:
            project = session.get(Project, project_id)
            assert project is not None
            project.current_run_no = max(project.current_run_no, run_no)
            run = _RunRepo(session).add(
                org_id=org_id,
                project_id=project_id,
                run_no=run_no,
                status=status,
            )
            return run.id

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
            _ProjectDocumentRepo(session).add(
                org_id=org_id,
                project_id=project_id,
                document_id=document_id,
            )
        return document_id

    def entity(self, name: str) -> uuid.UUID:
        with task_context(None, "svc:test"), session_scope(None) as session:
            entity = _EntityRepo(session).add(kind="company", name=name)
            return entity.id

    def pending_candidate(self, org_id: uuid.UUID, project_id: uuid.UUID) -> uuid.UUID:
        """Two public entities, one of them linked to a project fact, and an unresolved candidate."""
        entity_a = self.entity(f"候选甲-{uuid.uuid4().hex[:8]}")
        entity_b = self.entity(f"候选乙-{uuid.uuid4().hex[:8]}")
        document_id = self.document(org_id, project_id)
        with task_context(org_id, "svc:test"), session_scope(org_id) as session:
            extraction = _ExtractionRunRepo(session).add(
                org_id=org_id,
                project_id=project_id,
                document_id=document_id,
                fact_kind="shareholder",
                model="fake",
                prompt_version="v1",
                status="succeeded",
            )
            extraction_id = extraction.id
        with task_context(None, "svc:test"), session_scope(None) as session:
            _FactRepo(session).add(
                org_id=None,
                document_id=document_id,
                extraction_run_id=extraction_id,
                kind="shareholder",
                payload={},
                quote="招股说明书原文",
                page_start=1,
                page_end=1,
                verify_status="verified",
                merge_key=f"shareholder:{uuid.uuid4().hex[:8]}",
                subject_entity_id=entity_a,
            )
        with task_context(None, "svc:test"), session_scope(None) as session:
            candidate = _CandidateRepo(session).add(
                org_id=None,
                entity_a_id=min(entity_a, entity_b),
                entity_b_id=max(entity_a, entity_b),
                kind="possibly_same_person",
                confidence="0.800",
                evidence=[],
            )
            return candidate.id

    def flag(
        self,
        org_id: uuid.UUID,
        project_id: uuid.UUID,
        *,
        review_status: str = "open",
        outcome: str = "hit",
        rule_id: str = "CN-01",
    ) -> uuid.UUID:
        with task_context(org_id, "svc:test"), session_scope(org_id) as session:
            rule_set = session.execute(
                select(RuleSet).where(RuleSet.code == "cn_ipo", RuleSet.is_active.is_(True))
            ).scalar_one()
            rule_run = _RuleRunRepo(session).add(
                org_id=org_id,
                project_id=project_id,
                rule_set_id=rule_set.id,
                status="succeeded",
                graph_backend="neo4j",
                coverage={},
                finished_at=datetime.now(UTC),
            )
            flag = _FlagRepo(session).add(
                org_id=org_id,
                project_id=project_id,
                rule_run_id=rule_run.id,
                rule_id=rule_id,
                rule_version="1.0.0",
                severity="high",
                outcome=outcome,
                path=[],
                evidence=[],
                sac_refs=[],
                missing_requirements=[],
                review_status=review_status,
                dedupe_key=f"{rule_id}:{uuid.uuid4().hex}",
            )
            return flag.id

    def project_row(self, org_id: uuid.UUID, project_id: uuid.UUID) -> Project:
        with session_scope(org_id) as session:
            row = session.get(Project, project_id)
            assert row is not None
            return row

    def run_row(self, org_id: uuid.UUID, project_id: uuid.UUID) -> ProjectRun:
        with session_scope(org_id) as session:
            row = session.execute(select(ProjectRun).where(ProjectRun.project_id == project_id)).scalar_one()
            return row

    def set_run_status(self, org_id: uuid.UUID, project_id: uuid.UUID, status: str) -> None:
        with task_context(org_id, "svc:test"), session_scope(org_id) as session:
            session.execute(
                update(ProjectRun).where(ProjectRun.project_id == project_id).values(status=status)
            )

    def reviews(self, org_id: uuid.UUID, project_id: uuid.UUID) -> list[Any]:
        from nexus_common.models import Review

        with session_scope(org_id) as session:
            return list(
                session.execute(select(Review).where(Review.project_id == project_id)).scalars().all()
            )


@pytest.fixture
def seed(pg_urls: dict[str, str]) -> Seed:
    return Seed(pg_urls)


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app())


def headers(org_id: uuid.UUID, *, user_id: uuid.UUID | None = None) -> dict[str, str]:
    principal = Principal(
        user_id=user_id,
        org_id=org_id,
        org_code="test-org",
        roles=frozenset({"reviewer"}),
        group_codes=frozenset(),
        actor=f"user:{user_id}" if user_id else "svc:test",
    )
    return {
        SERVICE_TOKEN_HEADER: SERVICE_TOKEN,
        PRINCIPAL_HEADER: encode_principal_header(principal),
    }
