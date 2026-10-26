"""Private document uploads (US-23): register the gateway's MinIO objects as documents.

The gateway has already validated size/type and written every file to ``private-<org_id>``; vault
re-reads the object to verify the sha256 (the gateway's claim is not trusted blindly), creates the
``upload_batches`` / ``documents`` / ``project_documents`` rows in one transaction and then queues
``vault.import_document`` for each new document.
"""

from __future__ import annotations

import datetime
import hashlib
import uuid

from loguru import logger
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from nexus_common.config import get_settings
from nexus_common.context import trace_id_var
from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_common.models import Document, OrgSetting, PipelineTask, ProjectDocument
from nexus_contracts.generated.internal import (
    UploadBatchRequest,
    UploadBatchResult,
    UploadedDocument,
    UploadFileRequest,
)
from nexus_vault.repo import (
    DocumentRepo,
    ProjectDocumentRepo,
    ProjectRepo,
    UploadBatchRepo,
)
from nexus_vault.service import dispatch, objects

DEFAULT_RETENTION_DAYS = 365
#: ``pipeline_tasks.step`` of the vault import task (contracts/tasks.yaml).
TASK_STEP = "vault_import"


def retention_days(session: Session, org_id: uuid.UUID) -> int:
    """``org_settings.private_retention_days`` (default 365 when the org has no settings row)."""
    row = session.get(OrgSetting, org_id)
    return int(row.private_retention_days) if row is not None else DEFAULT_RETENTION_DAYS


def _today() -> datetime.date:
    return datetime.datetime.now(datetime.UTC).date()


def _verify_object(org_id: uuid.UUID, upload: UploadFileRequest, *, max_bytes: int) -> None:
    data = objects.read_object(org_id, upload.object_key)
    if len(data) > max_bytes:
        raise NexusError(
            "FILE_TOO_LARGE",
            f"{upload.title} is larger than the private upload limit",
        )
    actual = hashlib.sha256(data).hexdigest()
    expected = upload.sha256.lower()
    if actual != expected:
        raise NexusError(
            "VALIDATION_ERROR",
            f"sha256 mismatch for uploaded object {upload.object_key!r}: expected {expected}, computed {actual}",
        )


def _find_existing(session: Session, org_id: uuid.UUID, sha256: str) -> Document | None:
    """Same org + same bytes = the same document (``documents_private_sha_uq``); reuse instead of failing."""
    stmt = select(Document).where(
        Document.org_id == org_id,
        Document.sha256 == sha256,
        Document.is_deleted == 0,
    )
    return session.execute(stmt).scalar_one_or_none()


def create_upload_batch(req: UploadBatchRequest, *, org_id: uuid.UUID, actor: str) -> UploadBatchResult:
    """Register one batch of already-uploaded private files and queue the import tasks."""
    settings = get_settings()
    trace_id = trace_id_var.get()
    if len(req.files) > settings.upload_max_files:
        raise NexusError("VALIDATION_ERROR", f"at most {settings.upload_max_files} files per batch")

    created: list[tuple[uuid.UUID, str, str]] = []
    with session_scope(org_id) as session:
        project = ProjectRepo(session).get(req.project_id)
        if project is None:
            raise NexusError("PROJECT_NOT_FOUND", f"project {req.project_id} not found")
        days = retention_days(session, org_id)
        retention_until = _today() + datetime.timedelta(days=days)
        batch = UploadBatchRepo(session).add(
            org_id=org_id,
            project_id=project.id,
            status="open",
            file_count=len(req.files),
            note=req.note,
        )
        documents = DocumentRepo(session)
        links = ProjectDocumentRepo(session)
        for upload in req.files:
            _verify_object(org_id, upload, max_bytes=settings.private_max_upload_bytes)
            document = _find_existing(session, org_id, upload.sha256.lower())
            if document is None:
                document = documents.add(
                    org_id=org_id,
                    source="upload",
                    doc_type=upload.doc_type,
                    title=upload.title,
                    object_key=upload.object_key,
                    sha256=upload.sha256.lower(),
                    mime_type=upload.mime_type,
                    is_synthetic=bool(upload.is_synthetic),
                    parse_status="pending",
                    retention_until=retention_until,
                    upload_batch_id=batch.id,
                    source_note=req.note,
                )
            linked = session.execute(
                select(ProjectDocument.id).where(
                    ProjectDocument.project_id == project.id,
                    ProjectDocument.document_id == document.id,
                    ProjectDocument.is_deleted == 0,
                )
            ).first()
            if linked is None:
                links.add(org_id=org_id, project_id=project.id, document_id=document.id)
            created.append((document.id, document.doc_type, document.title))

        batch.status = "processing"
        batch.updated_by = actor
        batch_id = batch.id
        project_id = project.id
        files = [
            UploadedDocument(
                document_id=document_id,
                title=title,
                doc_type=doc_type,
                sha256=req.files[index].sha256.lower(),
                parse_status="pending",
                retention_until=retention_until,
            )
            for index, (document_id, doc_type, title) in enumerate(created)
        ]

    task_ids: list[str] = []
    for document_id, doc_type, _ in created:
        task_ids.append(
            dispatch.dispatch_import_document(
                org_id=org_id,
                actor=actor,
                project_id=project_id,
                document_id=document_id,
                doc_type=doc_type,
                trace_id=trace_id,
            )
        )
    logger.info(
        "vault: upload batch {batch_id} registered {count} file(s)",
        batch_id=str(batch_id),
        count=len(created),
    )
    return UploadBatchResult(batch_id=batch_id, project_id=project_id, files=files, task_ids=task_ids)


def mark_batch_failed(org_id: uuid.UUID, document_id: uuid.UUID, error: str) -> None:
    """Mark the upload batch of ``document_id`` failed (called by the Celery task on any error)."""
    try:
        with session_scope(org_id) as session:
            document = DocumentRepo(session).get(document_id)
            if document is None or document.upload_batch_id is None:
                return
            batch = UploadBatchRepo(session).get(document.upload_batch_id)
            if batch is None or batch.status == "imported":
                return
            batch.status = "failed"
            batch.updated_by = "svc:vault"
        logger.warning(
            "vault: upload batch marked failed for document {document_id}: {error}",
            document_id=str(document_id),
            error=error[:200],
        )
    except Exception:  # pragma: no cover - best effort, the task error is what matters
        logger.warning(
            "vault: could not mark upload batch failed for document {document_id}",
            document_id=str(document_id),
        )


def mark_batch_imported(org_id: uuid.UUID, document_id: uuid.UUID) -> None:
    """Batch reaches ``imported`` once every document of the batch has a succeeded vault import task."""
    with session_scope(org_id) as session:
        document = DocumentRepo(session).get(document_id)
        if document is None or document.upload_batch_id is None:
            return
        batch_documents = list(
            session.execute(
                select(Document.id).where(
                    Document.upload_batch_id == document.upload_batch_id,
                    Document.is_deleted == 0,
                )
            ).scalars()
        )
        done = session.execute(
            select(func.count(PipelineTask.id)).where(
                PipelineTask.step == TASK_STEP,
                PipelineTask.is_deleted == 0,
                PipelineTask.status == "succeeded",
                PipelineTask.document_id.in_(batch_documents),
            )
        ).scalar_one()
        batch = UploadBatchRepo(session).get(document.upload_batch_id)
        if batch is None:
            return
        batch.status = "imported" if int(done) >= len(batch_documents) else "processing"
        batch.updated_by = "svc:vault"


__all__ = [
    "DEFAULT_RETENTION_DAYS",
    "create_upload_batch",
    "mark_batch_failed",
    "mark_batch_imported",
    "retention_days",
]
