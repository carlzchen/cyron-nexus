"""Celery dispatch used by vault (contracts/tasks.yaml names are fixed)."""

from __future__ import annotations

import uuid
from typing import Any

from nexus_common.celery_app import app


def dispatch_import_document(
    *,
    org_id: uuid.UUID,
    actor: str,
    project_id: uuid.UUID,
    document_id: uuid.UUID,
    doc_type: str,
    trace_id: str,
) -> str:
    """Queue ``vault.import_document`` and return the Celery task id."""
    payload: dict[str, Any] = {
        "org_id": str(org_id),
        "actor": actor,
        "project_id": str(project_id),
        "document_id": str(document_id),
        "doc_type": doc_type,
        "trace_id": trace_id,
    }
    return str(app.send_task("vault.import_document", kwargs=payload, queue="vault").id)


def dispatch_private_extraction(
    *,
    org_id: uuid.UUID,
    actor: str,
    project_id: uuid.UUID,
    document_id: uuid.UUID,
    doc_type: str,
    trace_id: str,
) -> str:
    """Queue ``extract.extract_private_document`` (contract) and return the Celery task id."""
    payload: dict[str, Any] = {
        "org_id": str(org_id),
        "actor": actor,
        "project_id": str(project_id),
        "document_id": str(document_id),
        "doc_type": doc_type,
        "trace_id": trace_id,
    }
    return str(app.send_task("extract.extract_private_document", kwargs=payload, queue="extract").id)


__all__ = ["dispatch_import_document", "dispatch_private_extraction"]
