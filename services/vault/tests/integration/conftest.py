"""Integration fixtures for the vault service (shared Postgres, fake MinIO, fake Celery dispatch).

Every test builds its own org/project/document with random UUIDs so this suite is parallel-safe.
MinIO is replaced by :class:`FakeObjects` (bytes stored in memory) so no extra container is needed;
the object-store boundary is exactly ``nexus_vault.service.objects``.
"""

from __future__ import annotations

import base64
import hashlib
import io
import os
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlalchemy import select

from nexus_common.auth import Principal, internal_principal
from nexus_common.config import get_settings
from nexus_common.context import actor_var, org_id_var, task_context
from nexus_common.db import Repository, reset_engine, session_scope
from nexus_common.models import (
    Document,
    OrgSetting,
    PipelineTask,
    Project,
    ProjectDocument,
    ProjectGroup,
    UploadBatch,
    User,
)
from nexus_vault.app import app
from nexus_vault.service import objects

SERVICE_TOKEN = "t53-vault-integration-service-token"
os.environ["NEXUS_SERVICE_TOKEN"] = SERVICE_TOKEN
os.environ["NEXUS_DATA_KEY"] = base64.b64encode(b"0123456789abcdef0123456789abcdef").decode()
get_settings.cache_clear()

CMB_HEADER = ["交易日期", "交易金额", "余额", "对方户名", "对方账号", "摘要"]


class _GroupRepo(Repository[ProjectGroup]):
    model = ProjectGroup


class _ProjectRepo(Repository[Project]):
    model = Project


class _DocumentRepo(Repository[Document]):
    model = Document


class _ProjectDocumentRepo(Repository[ProjectDocument]):
    model = ProjectDocument


class _UploadBatchRepo(Repository[UploadBatch]):
    model = UploadBatch


class _UserRepo(Repository[User]):
    model = User


class _OrgSettingRepo(Repository[OrgSetting]):
    model = OrgSetting


def _dsn(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


def xlsx_bytes(rows: list[list[Any]]) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    for row in rows:
        sheet.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def cmb_xlsx(transactions: list[list[Any]]) -> bytes:
    return xlsx_bytes([["招商银行交易流水明细"], CMB_HEADER, *transactions])


class FakeObjects:
    """In-memory replacement for ``nexus_vault.service.objects`` (private-<org> bucket)."""

    def __init__(self) -> None:
        self.blobs: dict[tuple[uuid.UUID, str], bytes] = {}
        self.deleted: list[tuple[uuid.UUID, str]] = []
        self.reads: list[tuple[uuid.UUID, str]] = []

    def put(self, org_id: uuid.UUID, key: str, data: bytes) -> str:
        self.blobs[(org_id, objects.object_key(org_id, key))] = data
        return key

    def read_object(self, org_id: uuid.UUID, key: str) -> bytes:
        normalised = objects.object_key(org_id, key)
        self.reads.append((org_id, normalised))
        return self.blobs[(org_id, normalised)]

    def stat_size(self, org_id: uuid.UUID, key: str) -> int:
        return len(self.blobs.get((org_id, objects.object_key(org_id, key)), b""))

    def delete_object(self, org_id: uuid.UUID, key: str) -> None:
        normalised = objects.object_key(org_id, key)
        self.deleted.append((org_id, normalised))
        self.blobs.pop((org_id, normalised), None)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(objects, "read_object", self.read_object)
        monkeypatch.setattr(objects, "stat_size", self.stat_size)
        monkeypatch.setattr(objects, "delete_object", self.delete_object)


@dataclass(frozen=True)
class BankFiles:
    """Small builders for statement fixtures (kept in conftest so every test module can use them)."""

    header: list[str] = field(default_factory=lambda: list(CMB_HEADER))

    def cmb(self, transactions: list[list[Any]]) -> bytes:
        return cmb_xlsx(transactions)

    def xlsx(self, rows: list[list[Any]]) -> bytes:
        return xlsx_bytes(rows)


@pytest.fixture
def bank_files() -> BankFiles:
    return BankFiles()


@dataclass(frozen=True)
class DocumentRecord:
    id: uuid.UUID
    object_key: str
    sha256: str


@dataclass
class Seed:
    """Minimal seeder: one org, project group, project, user and private documents per test."""

    pg_urls: dict[str, str]
    storage: FakeObjects

    def org(self) -> uuid.UUID:
        org_id = uuid.uuid4()
        with psycopg.connect(_dsn(self.pg_urls["owner"]), autocommit=True) as connection:
            connection.execute(
                "INSERT INTO orgs(id,code,name,kind,created_by,updated_by) "
                "VALUES (%s,%s,'vault 测试机构','broker','svc:test','svc:test')",
                (org_id, f"vault-{org_id.hex[:10]}"),
            )
        return org_id

    def settings(self, org_id: uuid.UUID, *, retention_days: int = 365, allow_cloud: bool = False) -> None:
        with task_context(org_id, "svc:test"), session_scope(org_id) as session:
            _OrgSettingRepo(session).add(
                org_id=org_id,
                private_retention_days=retention_days,
                allow_cloud_llm_for_private=allow_cloud,
            )

    def user(self, org_id: uuid.UUID) -> uuid.UUID:
        with task_context(org_id, "svc:test"), session_scope(org_id) as session:
            row = _UserRepo(session).add(
                org_id=org_id,
                keycloak_sub=f"sub-{uuid.uuid4().hex[:12]}",
                display_name="测试分析师",
                email=f"analyst-{uuid.uuid4().hex[:8]}@example.com",
            )
            return row.id

    def project(self, org_id: uuid.UUID) -> uuid.UUID:
        with task_context(org_id, "svc:test"), session_scope(org_id) as session:
            group = _GroupRepo(session).add(org_id=org_id, code=f"g-{uuid.uuid4().hex[:10]}", name="项目组")
            project = _ProjectRepo(session).add(
                org_id=org_id,
                group_id=group.id,
                scenario="cn_ipo",
                issuer_key=f"private:{uuid.uuid4().hex[:10]}",
                title="发行人甲股份有限公司",
                exchange="sse",
                board="star",
                current_run_no=1,
            )
            return project.id

    def upload_batch(
        self, org_id: uuid.UUID, project_id: uuid.UUID, *, file_count: int = 1, status: str = "processing"
    ) -> uuid.UUID:
        with task_context(org_id, "svc:test"), session_scope(org_id) as session:
            batch = _UploadBatchRepo(session).add(
                org_id=org_id,
                project_id=project_id,
                status=status,
                file_count=file_count,
                note="测试上传",
            )
            return batch.id

    def document(
        self,
        org_id: uuid.UUID,
        project_id: uuid.UUID,
        *,
        content: bytes,
        doc_type: str = "bank_statement",
        title: str = "流水.xlsx",
        mime_type: str = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        retention_until: Any = None,
        batch_id: uuid.UUID | None = None,
        object_key: str | None = None,
    ) -> DocumentRecord:
        digest = hashlib.sha256(content).hexdigest()
        key = object_key or f"uploads/{uuid.uuid4().hex}/{Path(title).name}"
        self.storage.put(org_id, key, content)
        with task_context(org_id, "svc:test"), session_scope(org_id) as session:
            document = _DocumentRepo(session).add(
                org_id=org_id,
                source="upload",
                doc_type=doc_type,
                title=title,
                object_key=key,
                sha256=digest,
                mime_type=mime_type,
                parse_status="pending",
                retention_until=retention_until,
                upload_batch_id=batch_id,
            )
            _ProjectDocumentRepo(session).add(org_id=org_id, project_id=project_id, document_id=document.id)
            return DocumentRecord(id=document.id, object_key=key, sha256=digest)

    def document_row(self, org_id: uuid.UUID, document_id: uuid.UUID) -> Document | None:
        with session_scope(org_id) as session:
            return session.get(Document, document_id)

    def batch_row(self, org_id: uuid.UUID, batch_id: uuid.UUID) -> UploadBatch | None:
        with session_scope(org_id) as session:
            return session.get(UploadBatch, batch_id)

    def pipeline_tasks(self, org_id: uuid.UUID, document_id: uuid.UUID) -> list[PipelineTask]:
        with session_scope(org_id) as session:
            return list(
                session.execute(select(PipelineTask).where(PipelineTask.document_id == document_id)).scalars()
            )


@pytest.fixture(scope="module", autouse=True)
def _fresh_engine(pg_urls: dict[str, str]) -> Iterator[None]:
    del pg_urls
    reset_engine()
    yield
    reset_engine()


@pytest.fixture
def storage(monkeypatch: pytest.MonkeyPatch) -> FakeObjects:
    fake = FakeObjects()
    fake.install(monkeypatch)
    return fake


@pytest.fixture
def seed(pg_urls: dict[str, str], storage: FakeObjects) -> Seed:
    return Seed(pg_urls=pg_urls, storage=storage)


@pytest.fixture
def make_client() -> Iterator[Any]:
    """Factory: TestClient with the internal-service principal replaced by a fixed org/user."""
    clients: list[TestClient] = []

    def _make(org_id: uuid.UUID, *, user_id: uuid.UUID | None = None, actor: str | None = None) -> TestClient:
        principal = Principal(
            user_id=user_id,
            org_id=org_id,
            org_code="vault-test",
            roles=frozenset({"analyst"}),
            group_codes=frozenset(),
            actor=actor or f"user:{user_id or 'anonymous'}",
        )

        def _override() -> Principal:
            org_id_var.set(org_id)
            actor_var.set(principal.actor)
            return principal

        app.dependency_overrides[internal_principal] = _override
        client = TestClient(app)
        clients.append(client)
        return client

    yield _make
    app.dependency_overrides.clear()
