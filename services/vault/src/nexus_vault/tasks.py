"""Celery tasks. Names, args and returns are fixed by contracts/tasks.yaml."""

from __future__ import annotations

import uuid
from typing import Any

from celery import Task
from loguru import logger
from sqlalchemy import select

from nexus_common import degrade
from nexus_common.celery_app import app
from nexus_common.context import task_context
from nexus_common.db import session_scope
from nexus_common.errors import NexusError, TransientError
from nexus_common.models import Document, Project, ProjectDocument
from nexus_common.tasks import begin, fail, finish
from nexus_common.tasks import task_key as make_task_key
from nexus_vault.repo import DocumentRepo
from nexus_vault.service import dispatch, uploads
from nexus_vault.service.bank import propose_for_document
from nexus_vault.service.private_llm import ensure_local_model_available
from nexus_vault.service.purge import purge_expired_documents

#: contracts/tasks.yaml version: part of the task_key, bumped by the planner on incompatible changes.
TASK_VERSION = 1
STEP = "vault_import"
TASK_KEY_TEMPLATE = "{project_id}:vault_import:{document_id}:v" + str(TASK_VERSION)
PURGE_TASK_KEY_TEMPLATE = "{project_id}:vault_import:purge:{inputs_digest}:v" + str(TASK_VERSION)
#: Platform-scoped tasks carry the all-zero UUID placeholder (contracts/tests/test_contracts_constants.py).
PLATFORM_PROJECT_ID = uuid.UUID(int=0)
PRIVATE_EXTRACTION_DOC_TYPES = frozenset({"contract", "visit_record", "confirmation"})
#: Private doc types whose successful import changes the facts seen by the private rule set.
RERUN_DOC_TYPES = frozenset({"bank_statement", *PRIVATE_EXTRACTION_DOC_TYPES})
_FAIL_CODES = {
    "LOCAL_MODEL_UNAVAILABLE": "local_model_unavailable",
    "LLM_OUTPUT_INVALID": "llm_output_invalid",
    "UPSTREAM_UNAVAILABLE": "upstream_unavailable",
}


def _as_uuid(value: str | uuid.UUID) -> uuid.UUID:
    return value if isinstance(value, uuid.UUID) else uuid.UUID(value)


def _celery_id(task: Task) -> str:
    return str(getattr(task.request, "id", None) or "")


def _fail_code(exc: BaseException) -> str:
    if isinstance(exc, NexusError):
        return _FAIL_CODES.get(exc.code, "internal")
    return "internal"


def _document_of_project(org_id: uuid.UUID, project_id: uuid.UUID, document_id: uuid.UUID) -> Document:
    with session_scope(org_id) as session:
        document = DocumentRepo(session).get(document_id)
        if document is None:
            raise NexusError("DOCUMENT_NOT_FOUND", f"document {document_id} not found")
        linked = session.execute(
            select(ProjectDocument.id).where(
                ProjectDocument.project_id == project_id,
                ProjectDocument.document_id == document_id,
                ProjectDocument.is_deleted == 0,
            )
        ).first()
        if linked is None:
            raise NexusError("DOCUMENT_NOT_FOUND", f"document {document_id} is not part of the project")
        return document


def _mark_parsed(org_id: uuid.UUID, document_id: uuid.UUID) -> None:
    with session_scope(org_id) as session:
        document = DocumentRepo(session).get(document_id)
        if document is not None:
            document.parse_status = "parsed"
            document.updated_by = "svc:vault"


def run_import(
    *,
    org_id: uuid.UUID,
    project_id: uuid.UUID,
    document_id: uuid.UUID,
    doc_type: str,
    actor: str,
    trace_id: str = "",
) -> dict[str, Any]:
    """Body of ``vault.import_document`` (public for tests; the Celery task only adds idempotency)."""
    document = _document_of_project(org_id, project_id, document_id)
    if document.doc_type != doc_type:
        raise NexusError(
            "VALIDATION_ERROR",
            f"document {document_id} is {document.doc_type}, task says {doc_type}",
        )

    if doc_type == "bank_statement":
        result = propose_for_document(
            org_id=org_id,
            project_id=project_id,
            document_id=document_id,
            actor=actor,
        )
        _mark_parsed(org_id, document_id)
        return {
            "document_id": str(document_id),
            "doc_type": doc_type,
            "parse_status": "parsed",
            "bank_import_id": str(result.import_id),
            "extraction_task_id": None,
            "degraded_level": degrade.noted_level(),
        }

    if doc_type in PRIVATE_EXTRACTION_DOC_TYPES:
        # Fail before queueing anything: private documents may only be processed by the local model.
        ensure_local_model_available(org_id=org_id, document_id=document_id)
        with session_scope(org_id) as session:
            project = session.get(Project, project_id)
            if project is None:
                raise NexusError("PROJECT_NOT_FOUND", "project not found")
            run_no = max(1, project.current_run_no)
        extraction_task_id = dispatch.dispatch_private_extraction(
            org_id=org_id,
            actor=actor,
            project_id=project_id,
            document_id=document_id,
            doc_type=doc_type,
            trace_id=trace_id,
            run_no=run_no,
        )
        return {
            "document_id": str(document_id),
            "doc_type": doc_type,
            "parse_status": "partial",
            "bank_import_id": None,
            "extraction_task_id": extraction_task_id,
            "degraded_level": degrade.noted_level(),
        }

    # "other": kept for reference only, nothing downstream.
    return {
        "document_id": str(document_id),
        "doc_type": doc_type,
        "parse_status": "partial",
        "bank_import_id": None,
        "extraction_task_id": None,
        "degraded_level": degrade.noted_level(),
    }


@app.task(name="vault.import_document", bind=True, acks_late=True)
def import_document(
    self: Task,
    *,
    org_id: str,
    actor: str,
    project_id: str,
    document_id: str,
    doc_type: str,
    trace_id: str = "",
) -> dict:
    """Contract: contracts/tasks.yaml#vault.import_document."""
    org_uuid = _as_uuid(org_id)
    project_uuid = _as_uuid(project_id)
    document_uuid = _as_uuid(document_id)
    celery_id = _celery_id(self)
    task_key = make_task_key(TASK_KEY_TEMPLATE, project_id=str(project_uuid), document_id=str(document_uuid))
    with task_context(org_uuid, actor, trace_id, project_uuid, celery_id):
        cached = begin(
            task_key=task_key,
            step=STEP,
            org_id=org_uuid,
            project_id=project_uuid,
            celery_id=celery_id,
            document_id=document_uuid,
        )
        if cached is not None:
            # A deduplicated upload re-dispatches the same task_key (F4): the import itself is cached,
            # but the new batch still needs its status refreshed from the existing succeeded row.
            uploads.refresh_batch_status(org_uuid, document_uuid)
            return cached
        try:
            result = run_import(
                org_id=org_uuid,
                project_id=project_uuid,
                document_id=document_uuid,
                doc_type=doc_type,
                actor=actor,
                trace_id=trace_id,
            )
        except Exception as exc:
            if not isinstance(exc, TransientError):
                fail(task_key=task_key, error=_fail_code(exc), dead=False)
            # Refresh only after fail(): the batch is terminal once every document's task is.
            uploads.mark_batch_failed(org_uuid, document_uuid, f"{type(exc).__name__}: {exc}")
            logger.warning(
                "vault: import failed for document {document_id}: {error}",
                document_id=str(document_uuid),
                error=str(exc)[:300],
            )
            raise
        # finish() must commit the succeeded row first: refresh_batch_status counts task statuses (F3).
        result = finish(task_key=task_key, result=result)
        uploads.refresh_batch_status(org_uuid, document_uuid)
        if doc_type in RERUN_DOC_TYPES:
            uploads.request_rules_rerun(org_id=org_uuid, project_id=project_uuid)
        return result


@app.task(name="vault.purge_expired", bind=True, acks_late=True)
def purge_expired(
    self: Task,
    *,
    dry_run: bool = False,
    org_id: str | None = None,
    actor: str = "svc:vault",
    trace_id: str = "",
    inputs_digest: str = "",
    project_id: str | None = None,
) -> dict:
    """Contract: contracts/tasks.yaml#vault.purge_expired (platform scoped: no pipeline_tasks row)."""
    del (
        project_id
    )  # the contract sends the all-zero placeholder; the purge is org-agnostic unless org_id is set
    org_uuid = uuid.UUID(org_id) if org_id else None
    with task_context(None, actor, trace_id or f"purge:{inputs_digest}", None, _celery_id(self)):
        result = purge_expired_documents(org_id=org_uuid, dry_run=bool(dry_run))
        return {
            "deleted_documents": int(result["deleted_documents"]),
            "freed_bytes": int(result["freed_bytes"]),
        }


__all__ = ["PLATFORM_PROJECT_ID", "import_document", "purge_expired", "run_import"]
