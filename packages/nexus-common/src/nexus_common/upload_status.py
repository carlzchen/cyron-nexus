"""Derive private upload status from import, parsing and extraction tasks."""

from __future__ import annotations

import uuid
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from nexus_common.db import session_scope
from nexus_common.models import Document, PipelineTask, UploadBatch

Status = Literal["processing", "imported", "failed"]
PRIVATE_EXTRACTION_TYPES = frozenset({"contract", "visit_record", "confirmation"})
FAILED = frozenset({"failed", "dead", "cancelled", "skipped"})


def effective_upload_status(session: Session, batch: UploadBatch) -> Status:
    documents = list(
        session.scalars(
            select(Document).where(Document.upload_batch_id == batch.id, Document.is_deleted == 0)
        ).all()
    )
    if not documents or len(documents) < batch.file_count:
        return "processing"
    ids = [item.id for item in documents]
    tasks = session.scalars(
        select(PipelineTask)
        .where(
            PipelineTask.project_id == batch.project_id,
            PipelineTask.document_id.in_(ids),
            PipelineTask.is_deleted == 0,
        )
        .order_by(PipelineTask.created_at, PipelineTask.id)
    ).all()
    latest: dict[tuple[uuid.UUID, str], PipelineTask] = {}
    for task in tasks:
        if task.document_id is None:
            continue
        key = task.task_key
        for kind in ("vault_import", "parse", "extract_private"):
            if key.startswith(f"{batch.project_id}:{kind}:{task.document_id}:v"):
                latest[(task.document_id, kind)] = task
                break

    states: list[Status] = []
    for document in documents:
        imported = latest.get((document.id, "vault_import"))
        if imported is None or imported.status not in FAILED | {"succeeded"}:
            states.append("processing")
            continue
        if imported.status in FAILED:
            states.append("failed")
            continue
        if document.doc_type not in PRIVATE_EXTRACTION_TYPES:
            states.append("imported")
            continue
        parse = latest.get((document.id, "parse"))
        extract = latest.get((document.id, "extract_private"))
        if (
            document.parse_status == "failed"
            or (parse and parse.status in FAILED)
            or (extract and extract.status in FAILED)
        ):
            states.append("failed")
        elif document.parse_status in {"parsed", "partial"} and extract and extract.status == "succeeded":
            states.append("imported")
        else:
            states.append("processing")
    if "processing" in states:
        return "processing"
    return "failed" if "failed" in states else "imported"


def refresh_upload_status(org_id: uuid.UUID, document_id: uuid.UUID) -> None:
    """Persist a fresh status after a worker completes; safe under concurrent completions."""
    with session_scope(org_id) as session:
        document = session.get(Document, document_id)
        if document is None or document.org_id != org_id or document.upload_batch_id is None:
            return
        batch = session.execute(
            select(UploadBatch).where(UploadBatch.id == document.upload_batch_id).with_for_update()
        ).scalar_one_or_none()
        if batch is None or batch.is_deleted:
            return
        batch.status = effective_upload_status(session, batch)
        batch.updated_by = "svc:upload-status"
