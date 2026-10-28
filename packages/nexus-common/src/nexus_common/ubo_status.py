"""Keep saved KYB results from an earlier project run out of current views and exports."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from nexus_common.models import BankImport, Document, ExtractionRun, Fact, ProjectDocument, ProjectRun

PENDING_PRIVATE_REVIEW = "私有资料已更新，需重新核对规则和关系图"


def latest_project_run(session: Session, project_id: uuid.UUID) -> ProjectRun | None:
    return session.execute(
        select(ProjectRun)
        .where(ProjectRun.project_id == project_id, ProjectRun.is_deleted == 0)
        .order_by(ProjectRun.run_no.desc())
        .limit(1)
    ).scalar_one_or_none()


def ubo_result_is_current(project_run: Any, ubo_run: Any) -> bool:
    """A new, failed or unfinished pipeline cannot make an old result current."""
    if ubo_run is None or ubo_run.status != "succeeded" or ubo_run.ubo_incomplete is None:
        return False
    if project_run is None:
        return True  # a standalone historical/manual UBO calculation
    if project_run.status == "running":
        return False
    started = project_run.started_at
    if ubo_run.created_at is None or started is None or ubo_run.created_at < started:
        return False
    if project_run.status in {"failed", "cancelled"}:
        # An independently re-run calculation after the pipeline stopped is acceptable.
        return project_run.finished_at is not None and ubo_run.created_at > project_run.finished_at
    return project_run.status in {"interrupted", "succeeded"}


def private_evidence_newer(session: Session, project_id: uuid.UUID, computed_from: datetime) -> bool:
    """Conservatively invalidate a UBO result when linked private evidence changes later."""
    linked = (
        select(ProjectDocument.document_id)
        .join(Document, Document.id == ProjectDocument.document_id)
        .where(
            ProjectDocument.project_id == project_id,
            ProjectDocument.is_deleted == 0,
            Document.is_deleted == 0,
            Document.org_id.is_not(None),
        )
    )
    changed_link = session.execute(
        select(ProjectDocument.id)
        .join(Document, Document.id == ProjectDocument.document_id)
        .where(
            ProjectDocument.project_id == project_id,
            Document.org_id.is_not(None),
            or_(ProjectDocument.updated_at > computed_from, Document.updated_at > computed_from),
        )
        .limit(1)
    ).first()
    if changed_link is not None:
        return True
    changed_fact = session.execute(
        select(Fact.id).where(Fact.document_id.in_(linked), Fact.updated_at > computed_from).limit(1)
    ).first()
    if changed_fact is not None:
        return True
    changed_bank_import = session.execute(
        select(BankImport.id)
        .where(
            BankImport.project_id == project_id,
            BankImport.document_id.in_(linked),
            BankImport.updated_at > computed_from,
        )
        .limit(1)
    ).first()
    if changed_bank_import is not None:
        return True
    changed_extract = session.execute(
        select(ExtractionRun.id)
        .where(
            ExtractionRun.project_id == project_id,
            ExtractionRun.document_id.in_(linked),
            ExtractionRun.is_deleted == 0,
            or_(ExtractionRun.started_at > computed_from, ExtractionRun.finished_at > computed_from),
        )
        .limit(1)
    ).first()
    return changed_extract is not None


def private_documents_ready(session: Session, project_id: uuid.UUID) -> bool:
    """Return false until linked private documents are processed or manually reviewed.

    An upload before a UBO calculation is not evidence that its extraction already
    finished. Unknown, failed, partial, or untracked input therefore fails closed.
    """
    from nexus_common.models import PipelineTask

    documents = list(
        session.scalars(
            select(Document)
            .join(ProjectDocument, ProjectDocument.document_id == Document.id)
            .where(
                ProjectDocument.project_id == project_id,
                ProjectDocument.is_deleted == 0,
                Document.is_deleted == 0,
                Document.org_id.is_not(None),
            )
        ).all()
    )
    for document in documents:
        if document.doc_type in {"contract", "visit_record", "confirmation"}:
            if document.parse_status != "parsed":
                return False
            prefix = f"{project_id}:extract_private:{document.id}:v"
            task = session.execute(
                select(PipelineTask)
                .where(
                    PipelineTask.project_id == project_id,
                    PipelineTask.document_id == document.id,
                    PipelineTask.is_deleted == 0,
                    PipelineTask.task_key.startswith(prefix),
                )
                .order_by(PipelineTask.created_at.desc(), PipelineTask.id.desc())
                .limit(1)
            ).scalar_one_or_none()
            if task is None or task.status != "succeeded":
                return False
        elif document.doc_type == "bank_statement":
            bank = session.execute(
                select(BankImport)
                .where(
                    BankImport.project_id == project_id,
                    BankImport.document_id == document.id,
                    BankImport.is_deleted == 0,
                )
                .order_by(BankImport.created_at.desc(), BankImport.id.desc())
                .limit(1)
            ).scalar_one_or_none()
            if bank is None or bank.status != "imported":
                return False
        else:
            # Other private files are reference-only until explicitly processed.
            return False
    return True
