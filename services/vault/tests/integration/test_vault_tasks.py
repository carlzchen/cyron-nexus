"""Integration tests for the vault Celery tasks: AC5 (local-model fail closed) and AC6 (retention purge)."""

from __future__ import annotations

import datetime
import uuid
from typing import Any

import pytest
from sqlalchemy import func, select

from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_common.llm import FakeLLM
from nexus_common.models import AuditLog, Document, Page, ProjectDocument
from nexus_vault import tasks as vault_tasks

pytestmark = pytest.mark.integration


def _task_kwargs(org: uuid.UUID, project: uuid.UUID, document: Any, doc_type: str) -> dict[str, Any]:
    return {
        "org_id": str(org),
        "actor": "user:test-analyst",
        "project_id": str(project),
        "document_id": str(document.id),
        "doc_type": doc_type,
        "trace_id": "trace-t53",
    }


# --- AC5: private document + local model down -> LOCAL_MODEL_UNAVAILABLE, batch failed ----------


def test_contract_import_fails_closed_when_local_model_unavailable(seed: Any) -> None:
    org = seed.org()
    project = seed.project(org)
    seed.user(org)
    batch_id = seed.upload_batch(org, project, file_count=1)
    document = seed.document(
        org,
        project,
        content=b"%PDF-1.7 synthetic contract",
        doc_type="contract",
        title="采购合同.pdf",
        mime_type="application/pdf",
        batch_id=batch_id,
    )

    with FakeLLM.installed() as fake:
        fake.add("map_columns", RuntimeError("local vLLM connection refused"))
        with pytest.raises(NexusError) as error:
            vault_tasks.import_document.apply(kwargs=_task_kwargs(org, project, document, "contract")).get()

    assert error.value.code == "LOCAL_MODEL_UNAVAILABLE"
    batch = seed.batch_row(org, batch_id)
    assert batch is not None
    assert batch.status == "failed"
    # the private probe is routed to the local model only; DeepSeek is never called
    assert fake.calls
    assert all("deepseek" not in call["model"] for call in fake.calls)

    pipeline_tasks = seed.pipeline_tasks(org, document.id)
    assert pipeline_tasks
    assert pipeline_tasks[0].status == "failed"
    assert pipeline_tasks[0].error_code == "local_model_unavailable"


# --- AC6: purge expired private documents -------------------------------------------------------


def _expired_document(seed: Any, org: uuid.UUID, project: uuid.UUID, content: bytes) -> Any:
    yesterday = datetime.datetime.now(datetime.UTC).date() - datetime.timedelta(days=1)
    return seed.document(
        org,
        project,
        content=content,
        doc_type="contract",
        title="到期合同.pdf",
        mime_type="application/pdf",
        retention_until=yesterday,
    )


def test_purge_expired_deletes_original_soft_deletes_derived_and_audits(seed: Any) -> None:
    org = seed.org()
    project = seed.project(org)
    content = b"%PDF-1.7 expired private contract"
    document = _expired_document(seed, org, project, content)

    with session_scope(org) as session:
        session.add(
            Page(
                org_id=org,
                document_id=document.id,
                page_no=1,
                text_source="text_layer",
                parser="pymupdf",
                status="ok",
                created_by="svc:test",
                updated_by="svc:test",
            )
        )

    result = vault_tasks.purge_expired.apply(kwargs={"dry_run": False, "org_id": str(org)}).get()
    assert result["deleted_documents"] == 1
    assert result["freed_bytes"] == len(content)

    # MinIO object physically deleted
    assert seed.storage.deleted == [(org, document.object_key)]
    # document row soft-deleted and marked physically deleted
    with session_scope(org) as session:
        row = session.get(Document, document.id)
        assert row is not None
        assert row.is_deleted == 1
        assert row.physical_deleted_at is not None
        page = session.execute(select(Page).where(Page.document_id == document.id)).scalar_one()
        assert page.is_deleted == 1
        links = (
            session.execute(select(ProjectDocument).where(ProjectDocument.document_id == document.id))
            .scalars()
            .all()
        )
        assert links
        assert all(link.is_deleted == 1 for link in links)
        audit = (
            session.execute(
                select(AuditLog).where(
                    AuditLog.target_type == "document", AuditLog.target_id == str(document.id)
                )
            )
            .scalars()
            .all()
        )
    assert len(audit) == 1
    assert audit[0].action == "private_document.purge"
    assert audit[0].result == "ok"
    assert audit[0].detail["bytes"] == len(content)


def test_purge_dry_run_only_counts(seed: Any) -> None:
    org = seed.org()
    project = seed.project(org)
    content = b"%PDF-1.7 still here"
    document = _expired_document(seed, org, project, content)

    result = vault_tasks.purge_expired.apply(kwargs={"dry_run": True, "org_id": str(org)}).get()
    assert result == {"deleted_documents": 1, "freed_bytes": len(content)}
    assert seed.storage.deleted == []
    with session_scope(org) as session:
        row = session.get(Document, document.id)
        assert row is not None
        assert row.is_deleted == 0
        assert row.physical_deleted_at is None
        audits = session.execute(
            select(func.count()).select_from(AuditLog).where(AuditLog.org_id == org)
        ).scalar_one()
    assert audits == 0


def test_purge_ignores_documents_within_retention(seed: Any) -> None:
    org = seed.org()
    project = seed.project(org)
    tomorrow = datetime.datetime.now(datetime.UTC).date() + datetime.timedelta(days=1)
    doc_one = seed.document(
        org,
        project,
        content=b"%PDF-1.7 fresh one",
        doc_type="contract",
        title="a.pdf",
        retention_until=tomorrow,
    )
    doc_two = seed.document(
        org,
        project,
        content=b"%PDF-1.7 no retention",
        doc_type="contract",
        title="b.pdf",
        retention_until=None,
    )
    result = vault_tasks.purge_expired.apply(kwargs={"dry_run": False, "org_id": str(org)}).get()
    assert result["deleted_documents"] == 0
    assert seed.storage.deleted == []
    for record in (doc_one, doc_two):
        row = seed.document_row(org, record.id)
        assert row is not None
        assert row.is_deleted == 0
