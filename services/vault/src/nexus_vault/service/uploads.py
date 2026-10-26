"""Private document uploads (US-23): register the gateway's MinIO objects as documents.

The gateway has already validated size/type and written every file to ``private-<org_id>``; vault
re-reads the object to verify the sha256 (the gateway's claim is not trusted blindly), creates the
``upload_batches`` / ``documents`` / ``project_documents`` rows in one transaction and then queues
``vault.import_document`` for each new document.
"""

from __future__ import annotations

import datetime
import functools
import hashlib
import uuid
from typing import Any

from loguru import logger
from sqlalchemy import select
from sqlalchemy.orm import Session

from nexus_common.auth import Principal, encode_principal_header
from nexus_common.config import get_settings
from nexus_common.context import trace_id_var
from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_common.http import client, outbound_principal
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
#: Statuses that mean the import of one document will not change any more (tasks.yaml: succeeded/failed/dead).
TERMINAL_TASK_STATUSES = frozenset({"succeeded", "failed", "dead"})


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
            else:
                # Same bytes, same org: reuse the document row (documents_private_sha_uq) but attach it to
                # this batch, otherwise the gateway lists no files and the batch never leaves processing (F4).
                document.upload_batch_id = batch.id
                document.updated_by = actor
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


def _latest_task_statuses(session: Session, document_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
    """Latest ``vault_import`` pipeline task status for each document of a batch."""
    rows = session.execute(
        select(PipelineTask.document_id, PipelineTask.status)
        .where(
            PipelineTask.step == TASK_STEP,
            PipelineTask.is_deleted == 0,
            PipelineTask.document_id.in_(document_ids),
        )
        .order_by(PipelineTask.created_at)
    ).all()
    latest: dict[uuid.UUID, str] = {}
    for document_id, status in rows:
        if document_id is not None:
            latest[document_id] = status
    return latest


def refresh_batch_status(org_id: uuid.UUID, document_id: uuid.UUID) -> None:
    """Recompute ``upload_batches.status`` from the vault import tasks of its documents.

    ``open -> processing -> imported / failed`` (contracts/tasks.yaml). The batch only becomes terminal
    when **every** document has a terminal task (succeeded/failed/dead): ``imported`` when all succeeded,
    ``failed`` when at least one failed or went dead. Must be called *after* ``finish()``/``fail()``,
    otherwise the task row still says ``running`` (F3).
    """
    with session_scope(org_id) as session:
        document = DocumentRepo(session).get(document_id)
        if document is None or document.upload_batch_id is None:
            return
        batch = UploadBatchRepo(session).get(document.upload_batch_id)
        if batch is None:
            return
        batch_documents = list(
            session.execute(
                select(Document.id).where(
                    Document.upload_batch_id == batch.id,
                    Document.is_deleted == 0,
                )
            ).scalars()
        )
        if not batch_documents:
            return
        statuses = _latest_task_statuses(session, batch_documents)
        if any(statuses.get(item) not in TERMINAL_TASK_STATUSES for item in batch_documents):
            new_status = "processing"
        elif all(statuses.get(item) == "succeeded" for item in batch_documents):
            new_status = "imported"
        else:
            new_status = "failed"
        if batch.status in {"imported", "failed"} and new_status == "processing":
            # Never move a terminal batch back while a retried task is running.
            return
        if batch.status != new_status:
            batch.status = new_status
            batch.updated_by = "svc:vault"


def mark_batch_failed(org_id: uuid.UUID, document_id: uuid.UUID, error: str) -> None:
    """Refresh the batch after a failed task (it becomes ``failed`` once every sibling is terminal)."""
    try:
        refresh_batch_status(org_id, document_id)
        logger.warning(
            "vault: upload batch refreshed after a failed document {document_id}: {error}",
            document_id=str(document_id),
            error=error[:200],
        )
    except Exception:  # pragma: no cover - best effort, the task error is what matters
        logger.warning(
            "vault: could not refresh upload batch for document {document_id}",
            document_id=str(document_id),
        )


def mark_batch_imported(org_id: uuid.UUID, document_id: uuid.UUID) -> None:
    """Refresh the batch after a succeeded task (``imported`` once every document succeeded)."""
    refresh_batch_status(org_id, document_id)


def request_rules_rerun(*, org_id: uuid.UUID, project_id: uuid.UUID, actor: str = "svc:vault") -> bool:
    """Best-effort ``POST /internal/agent/projects/{id}/rerun-rules`` (contracts/internal.yaml).

    Private documents change the facts the private rule set sees, so vault asks agent to rerun rules.
    A missing/unreachable agent must never fail the upload or the import itself.
    """
    principal = Principal(user_id=None, org_id=org_id, org_code="", actor=actor)
    try:
        with client("agent") as http:
            with outbound_principal(encode_principal_header(principal)):
                response = http.post(f"/internal/agent/projects/{project_id}/rerun-rules")
        if response.status_code >= 400:
            logger.warning(
                "vault: rerun-rules rejected for project {project_id}: HTTP {status}",
                project_id=str(project_id),
                status=response.status_code,
            )
            return False
        return True
    except Exception as exc:  # pragma: no cover - best effort, the private data must still be stored
        logger.warning(
            "vault: could not trigger rerun-rules for project {project_id}: {error}",
            project_id=str(project_id),
            error=f"{type(exc).__name__}: {exc}"[:300],
        )
        return False


def _install_bank_confirm_rerun_hook() -> None:
    """Rerun private rules after a bank statement is confirmed (contracts/internal.yaml).

    ``confirm_bank_import`` lives in planner-owned ``service/bank.py``; this task owns only
    ``tasks.py`` / ``uploads.py``, so the vault router's confirmation entry point is wrapped here at
    import time instead of editing that file. The hook is idempotent and the rerun is best effort.
    """
    from nexus_vault.routers import bank as bank_router
    from nexus_vault.service import bank as bank_service

    original = bank_service.confirm_bank_import
    if getattr(original, "_nexus_rerun_hook", False):
        return

    @functools.wraps(original)
    def confirm_bank_import_and_rerun(*args: Any, **kwargs: Any) -> Any:
        result = original(*args, **kwargs)
        org_id = kwargs.get("org_id")
        project_id = getattr(result, "project_id", None)
        if isinstance(org_id, uuid.UUID) and isinstance(project_id, uuid.UUID):
            request_rules_rerun(org_id=org_id, project_id=project_id)
        return result

    confirm_bank_import_and_rerun._nexus_rerun_hook = True  # type: ignore[attr-defined]
    bank_service.confirm_bank_import = confirm_bank_import_and_rerun  # type: ignore[assignment]
    bank_router.confirm_bank_import = confirm_bank_import_and_rerun  # type: ignore[assignment]


_install_bank_confirm_rerun_hook()


__all__ = [
    "DEFAULT_RETENTION_DAYS",
    "TERMINAL_TASK_STATUSES",
    "create_upload_batch",
    "mark_batch_failed",
    "mark_batch_imported",
    "refresh_batch_status",
    "request_rules_rerun",
    "retention_days",
]
