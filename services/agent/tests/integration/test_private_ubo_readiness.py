"""Private upload processing must finish before a KYB result can be treated as current."""

import uuid
from typing import Any

import pytest
from sqlalchemy import func, select

from nexus_common.context import task_context
from nexus_common.db import session_scope
from nexus_common.models import BankImport, Document, PipelineTask, ProjectDocument
from nexus_common.ubo_status import private_documents_ready, private_evidence_newer

pytestmark = pytest.mark.integration


def test_private_contract_must_be_fully_parsed_and_extracted(seed: Any) -> None:
    org = seed.org()
    project = seed.project(org, scenario="kyb")
    with task_context(org, "svc:test"), session_scope(org) as session:
        assert private_documents_ready(session, project)
        document = Document(
            org_id=org,
            source="upload",
            doc_type="contract",
            title="测试合同",
            object_key=f"uploads/{uuid.uuid4()}.pdf",
            sha256=uuid.uuid4().hex * 2,
            mime_type="application/pdf",
            parse_status="pending",
            created_by="test",
            updated_by="test",
        )
        session.add(document)
        session.flush()
        doc_id = document.id
        session.add(
            ProjectDocument(
                org_id=org, project_id=project, document_id=doc_id, created_by="test", updated_by="test"
            )
        )
    with task_context(org, "svc:test"), session_scope(org) as session:
        assert not private_documents_ready(session, project)
        doc = session.get(Document, doc_id)
        assert doc is not None
        doc.parse_status = "parsed"
        task = PipelineTask(
            org_id=org,
            project_id=project,
            document_id=doc_id,
            run_no=1,
            step="extract",
            task_key=f"{project}:extract_private:{doc_id}:v1",
            status="running",
            created_by="test",
            updated_by="test",
        )
        session.add(task)
    with task_context(org, "svc:test"), session_scope(org) as session:
        assert not private_documents_ready(session, project)
        task = session.scalar(select(PipelineTask).where(PipelineTask.document_id == doc_id))
        assert task is not None
        task.status = "succeeded"
    with task_context(org, "svc:test"), session_scope(org) as session:
        assert private_documents_ready(session, project)
        doc = session.get(Document, doc_id)
        assert doc is not None
        doc.parse_status = "partial"
    with task_context(org, "svc:test"), session_scope(org) as session:
        assert not private_documents_ready(session, project)


@pytest.mark.parametrize("doc_type", ["bank_statement", "other"])
def test_unreviewed_private_documents_are_not_ready(seed: Any, doc_type: str) -> None:
    org = seed.org()
    project = seed.project(org, scenario="kyb")
    with task_context(org, "svc:test"), session_scope(org) as session:
        document = Document(
            org_id=org,
            source="upload",
            doc_type=doc_type,
            title="待处理资料",
            object_key=f"uploads/{uuid.uuid4()}.pdf",
            sha256=uuid.uuid4().hex * 2,
            mime_type="application/pdf",
            parse_status="parsed",
            created_by="test",
            updated_by="test",
        )
        session.add(document)
        session.flush()
        session.add(
            ProjectDocument(
                org_id=org, project_id=project, document_id=document.id, created_by="test", updated_by="test"
            )
        )
    with task_context(org, "svc:test"), session_scope(org) as session:
        assert not private_documents_ready(session, project)


def test_bank_import_and_removed_document_invalidate_older_evidence(seed: Any) -> None:
    org = seed.org()
    project = seed.project(org, scenario="kyb")
    with task_context(org, "svc:test"), session_scope(org) as session:
        document = Document(
            org_id=org,
            source="upload",
            doc_type="bank_statement",
            title="银行流水",
            object_key=f"uploads/{uuid.uuid4()}.pdf",
            sha256=uuid.uuid4().hex * 2,
            mime_type="application/pdf",
            parse_status="parsed",
            created_by="test",
            updated_by="test",
        )
        session.add(document)
        session.flush()
        link = ProjectDocument(
            org_id=org, project_id=project, document_id=document.id, created_by="test", updated_by="test"
        )
        session.add(link)
        session.flush()
        doc_id, link_id = document.id, link.id
    with task_context(org, "svc:test"), session_scope(org) as session:
        baseline = session.scalar(select(func.clock_timestamp()))
        assert not private_evidence_newer(session, project, baseline)
    with task_context(org, "svc:test"), session_scope(org) as session:
        imp = BankImport(
            org_id=org,
            project_id=project,
            document_id=doc_id,
            status="proposed",
            created_by="test",
            updated_by="test",
        )
        session.add(imp)
    with task_context(org, "svc:test"), session_scope(org) as session:
        assert private_evidence_newer(session, project, baseline)
        link = session.get(ProjectDocument, link_id)
        assert link is not None
        link.is_deleted = 1
    with task_context(org, "svc:test"), session_scope(org) as session:
        assert private_evidence_newer(session, project, baseline)
