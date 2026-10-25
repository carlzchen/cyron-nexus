"""Celery tasks. Names, args and returns are fixed by contracts/tasks.yaml."""

from __future__ import annotations

import uuid
from typing import Any

from celery import Task
from loguru import logger

from nexus_common import degrade
from nexus_common.celery_app import app
from nexus_common.context import task_context
from nexus_common.db import session_scope
from nexus_common.errors import NexusError, TransientError
from nexus_common.models import Document
from nexus_common.tasks import begin, finish
from nexus_parse_worker.repo import (
    DocumentRepo,
    collect_stats,
    embed_texts,
    failed_stats,
    load_pdf,
    persist_document,
    write_page_images,
)
from nexus_parse_worker.service.chunking import make_retrieval_chunks
from nexus_parse_worker.service.parsers import parse_pdf
from nexus_parse_worker.service.sections import build_sections

#: contracts/tasks.yaml version: part of the task_key, bumped by the planner on incompatible changes.
TASK_VERSION = 1
STEP = "parse"


@app.task(name="parse.parse_document", bind=True, acks_late=True)
def parse_document(
    self: Task, *, org_id: str, actor: str, project_id: str, run_no: int, trace_id: str, document_id: str
) -> dict:
    """Contract: contracts/tasks.yaml#parse.parse_document."""
    del run_no  # the task_key is per document, not per run (contracts/tasks.yaml)
    org_uuid = uuid.UUID(org_id)
    project_uuid = uuid.UUID(project_id)
    document_uuid = uuid.UUID(document_id)
    task_key = f"{project_id}:{STEP}:{document_id}:v{TASK_VERSION}"
    celery_id = str(self.request.id or "")

    with task_context(org_uuid, actor, trace_id, project_uuid, task_id=celery_id):
        cached = _begin(task_key, org_uuid=org_uuid, project_uuid=project_uuid, celery_id=celery_id)
        if cached is not None:
            logger.info("parse: {} already succeeded, returning the stored result", task_key)
            return cached
        result = _parse_document(document_uuid, org_uuid)
        return _finish(task_key, result)


def _parse_document(document_id: uuid.UUID, org_uuid: uuid.UUID) -> dict[str, Any]:
    """Read the file, parse it, write pages/sections/tables/chunks and return the contract statistics."""
    with session_scope(org_uuid) as session:
        document = DocumentRepo(session).get(document_id)
        if document is None:
            raise NexusError("DOCUMENT_NOT_FOUND", f"document {document_id} not found")
        if document.parse_status == "parsed":
            # Public documents are shared: another project already parsed this file (contract behavior).
            return collect_stats(session, document).as_dict()
        try:
            pdf_bytes = load_pdf(document)
        except Exception as exc:
            raise TransientError(f"could not read source file for document {document_id}") from exc

    try:
        parsed = parse_pdf(pdf_bytes)
    except Exception as exc:  # corrupt/unsupported PDF: this document cannot be parsed in M1
        logger.warning("parse failed for document {}: {}", document_id, type(exc).__name__)
        _mark_parse_failed(document)
        return failed_stats(document_id).as_dict()
    if not parsed.pages:
        logger.warning("document {} has no pages; marking it failed", document_id)
        _mark_parse_failed(document)
        return failed_stats(document_id).as_dict()

    sections = build_sections(parsed)
    chunks = make_retrieval_chunks(parsed, sections)
    embeddings = embed_texts([chunk.text for chunk in chunks])
    page_images = write_page_images(document, pdf_bytes)

    # Public documents are written in the platform session (org_id IS NULL), uploads in the org session.
    with session_scope(document.org_id) as session:
        stored = DocumentRepo(session).get(document_id)
        if stored is None:  # pragma: no cover - the row was just read above
            raise NexusError("DOCUMENT_NOT_FOUND", f"document {document_id} disappeared during parsing")
        stats = persist_document(
            session,
            document=stored,
            parsed=parsed,
            sections=sections,
            chunks=chunks,
            embeddings=embeddings,
            page_image_keys=page_images,
            degraded_level=degrade.noted_level(),
        )
    return stats.as_dict()


def _mark_parse_failed(document: Document) -> None:
    with session_scope(document.org_id) as session:
        DocumentRepo(session).update_parse_state(
            document.id, parse_status="failed", page_count=document.page_count or 0
        )


def _begin(task_key: str, *, org_uuid: uuid.UUID, project_uuid: uuid.UUID, celery_id: str) -> dict | None:
    """`nexus_common.tasks.begin`; common-tasks (T06) is a parallel wave-2 task, so tolerate its stub."""
    try:
        return begin(
            task_key=task_key,
            step=STEP,
            org_id=org_uuid,
            project_id=project_uuid,
            celery_id=celery_id,
        )
    except NotImplementedError:
        logger.debug("common-tasks stub: no pipeline_tasks bookkeeping for this run")
        return None


def _finish(task_key: str, result: dict) -> dict:
    try:
        return finish(task_key=task_key, result=result)
    except NotImplementedError:
        return result


__all__ = ["parse_document"]
