"""Integration fixtures for extract worker tests (shared pg container, local seeding helpers)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

import psycopg
import pytest
from sqlalchemy import select

from nexus_common import degrade
from nexus_common import tasks as common_tasks
from nexus_common.context import task_context
from nexus_common.db import Repository, reset_engine, session_scope
from nexus_common.models import (
    Document,
    Entity,
    Fact,
    Page,
    Project,
    ProjectDocument,
    ProjectGroup,
    Section,
)
from nexus_common.resilience import reset_breakers
from nexus_common.resilience._redis import redis_client


class _GroupRepo(Repository[ProjectGroup]):
    model = ProjectGroup


class _ProjectRepo(Repository[Project]):
    model = Project


class _DocumentRepo(Repository[Document]):
    model = Document


class _ProjectDocumentRepo(Repository[ProjectDocument]):
    model = ProjectDocument


class _PageRepo(Repository[Page]):
    model = Page


class _SectionRepo(Repository[Section]):
    model = Section


class _EntityRepo(Repository[Entity]):
    model = Entity


def _dsn(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


@pytest.fixture(scope="module", autouse=True)
def _fresh_engine(pg_urls: dict[str, str], redis_url: str) -> None:
    del redis_url  # the LLM breaker stores its state in Redis
    reset_engine()
    yield
    reset_engine()


@pytest.fixture(autouse=True)
def _reset_degrade(redis_url: str) -> None:
    """Degrade notes and breaker state are process/Redis-global; isolate this module from earlier tests."""
    del redis_url
    degrade.reset()
    reset_breakers()
    client = redis_client()
    keys = list(client.scan_iter("breaker:*"))
    if keys:
        client.delete(*keys)
    reset_breakers()


@pytest.fixture(autouse=True)
def stub_pipeline_tasks(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """T06 is a separate task; isolate this worker from the pipeline_tasks bookkeeping."""
    state: dict[str, object] = {"begins": [], "finished": {}, "failed": []}

    def begin(**kwargs: object) -> None:
        state["begins"].append(kwargs)  # type: ignore[union-attr]
        return None

    def finish(*, task_key: str, result: dict) -> dict:
        state["finished"][task_key] = result  # type: ignore[index]
        return result

    def fail(**kwargs: object) -> None:
        state["failed"].append(kwargs)  # type: ignore[union-attr]

    monkeypatch.setattr(common_tasks, "begin", begin)
    monkeypatch.setattr(common_tasks, "finish", finish)
    monkeypatch.setattr(common_tasks, "fail", fail)
    return state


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

    def project(self, org_id: uuid.UUID, title: str = "发行人甲股份有限公司") -> uuid.UUID:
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
            )
            return project.id

    def document(
        self,
        org_id: uuid.UUID,
        project_id: uuid.UUID,
        *,
        public: bool = True,
        doc_type: str = "prospectus_filing",
        title: str = "招股说明书",
    ) -> uuid.UUID:
        source = "sse" if public else "upload"
        scope = None if public else org_id
        with task_context(scope, "svc:test"), session_scope(scope) as session:
            document = _DocumentRepo(session).add(
                org_id=scope,
                source=source,
                doc_type=doc_type,
                title=title,
                object_key=f"documents/{uuid.uuid4().hex}.pdf",
                sha256=uuid.uuid4().hex * 2,
                mime_type="application/pdf",
            )
            document_id = document.id
        with task_context(org_id, "svc:test"), session_scope(org_id) as session:
            _ProjectDocumentRepo(session).add(org_id=org_id, project_id=project_id, document_id=document_id)
        return document_id

    def section(
        self,
        org_id: uuid.UUID,
        document_id: uuid.UUID,
        *,
        kind: str,
        pages: dict[int, str],
        public: bool = True,
        title: str = "章节",
    ) -> uuid.UUID:
        scope = None if public else org_id
        with task_context(scope, "svc:test"), session_scope(scope) as session:
            for page_no, text in pages.items():
                _PageRepo(session).add(
                    org_id=scope,
                    document_id=document_id,
                    page_no=page_no,
                    text_=text,
                    text_source="text_layer",
                    parser="pymupdf",
                    status="ok",
                )
            section = _SectionRepo(session).add(
                org_id=scope,
                document_id=document_id,
                ordinal=0,
                level=1,
                title=title,
                path=title,
                kind=kind,
                start_page=min(pages),
                end_page=max(pages),
            )
            return section.id

    def facts(self, org_id: uuid.UUID, document_id: uuid.UUID) -> list[Fact]:
        with session_scope(org_id) as session:
            stmt = (
                select(Fact)
                .where(Fact.document_id == document_id, Fact.is_deleted == 0)
                .order_by(Fact.created_at, Fact.kind)
            )
            return list(session.execute(stmt).scalars().all())

    def project_row(self, org_id: uuid.UUID, project_id: uuid.UUID) -> Project:
        with session_scope(org_id) as session:
            row = _ProjectRepo(session).get(project_id)
            assert row is not None
            return row

    def all_entities(self, org_id: uuid.UUID, *, public: bool = True) -> list[object]:
        with session_scope(None if public else org_id) as session:
            return list(session.execute(select(Entity).where(Entity.is_deleted == 0)).scalars().all())


@pytest.fixture
def seed(pg_urls: dict[str, str]) -> Seed:
    return Seed(pg_urls)
