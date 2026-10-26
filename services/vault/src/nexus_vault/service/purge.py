"""Retention purge for private documents (US-23: 按机构保留期限物理删除).

Runs as a platform-scoped Celery task (``vault.purge_expired``) or from
``POST /internal/vault/purge``. For every expired private document it deletes the MinIO original,
soft-deletes the derived rows and writes one ``audit_logs`` row.
"""

from __future__ import annotations

import datetime
import uuid
from typing import Any

from loguru import logger
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from nexus_common.db import session_scope
from nexus_common.models import (
    AuditLog,
    BankImport,
    BankTransaction,
    Chunk,
    DocTable,
    Document,
    ExtractionRun,
    Fact,
    OcrRun,
    Org,
    Page,
    ProjectDocument,
    Section,
)
from nexus_vault.service import objects

#: The task contract asks for batches of at most 200 documents.
PURGE_BATCH_SIZE = 200
PURGE_ACTOR = "svc:vault"
_DERIVED_MODELS = (Page, Section, DocTable, Chunk, Fact, ExtractionRun, OcrRun)


def _today() -> datetime.date:
    return datetime.datetime.now(datetime.UTC).date()


def _all_org_ids() -> list[uuid.UUID]:
    with session_scope(None) as session:
        return list(session.execute(select(Org.id).where(Org.is_deleted == 0)).scalars())


def _soft_delete_derived(session: Session, document: Document) -> None:
    """Soft-delete every row derived from the document (never a hard DELETE: reviews may reference it)."""
    for model in _DERIVED_MODELS:
        statement = (
            update(model)
            .where(model.document_id == document.id, model.is_deleted == 0)
            .values(is_deleted=1, updated_by=PURGE_ACTOR)
        )
        session.execute(statement)

    import_ids = list(
        session.execute(
            select(BankImport.id).where(BankImport.document_id == document.id, BankImport.is_deleted == 0)
        ).scalars()
    )
    if import_ids:
        session.execute(
            update(BankTransaction)
            .where(BankTransaction.import_id.in_(import_ids), BankTransaction.is_deleted == 0)
            .values(is_deleted=1, updated_by=PURGE_ACTOR)
        )
        session.execute(
            update(BankImport)
            .where(BankImport.document_id == document.id, BankImport.is_deleted == 0)
            .values(is_deleted=1, updated_by=PURGE_ACTOR)
        )
    session.execute(
        update(ProjectDocument)
        .where(ProjectDocument.document_id == document.id, ProjectDocument.is_deleted == 0)
        .values(is_deleted=1, updated_by=PURGE_ACTOR)
    )


def _purge_one_org(org_id: uuid.UUID, *, dry_run: bool) -> tuple[int, int]:
    today = _today()
    deleted = 0
    freed = 0
    with session_scope(org_id) as session:
        expired = list(
            session.execute(
                select(Document)
                .where(
                    Document.org_id == org_id,
                    Document.source == "upload",
                    Document.is_deleted == 0,
                    Document.physical_deleted_at.is_(None),
                    Document.retention_until.is_not(None),
                    Document.retention_until < today,
                )
                .order_by(Document.retention_until)
                .limit(PURGE_BATCH_SIZE)
            ).scalars()
        )
        for document in expired:
            size = objects.stat_size(org_id, document.object_key)
            deleted += 1
            freed += size
            if dry_run:
                continue
            objects.delete_object(org_id, document.object_key)
            _soft_delete_derived(session, document)
            session.add(
                AuditLog(
                    org_id=org_id,
                    actor=PURGE_ACTOR,
                    action="private_document.purge",
                    target_type="document",
                    target_id=str(document.id),
                    result="ok",
                    detail={
                        "bytes": size,
                        "retention_until": document.retention_until.isoformat()
                        if document.retention_until
                        else None,
                    },
                    created_by=PURGE_ACTOR,
                )
            )
            document.physical_deleted_at = datetime.datetime.now(datetime.UTC)
            document.is_deleted = 1
            document.updated_by = PURGE_ACTOR
    return deleted, freed


def purge_expired_documents(*, org_id: uuid.UUID | None = None, dry_run: bool = False) -> dict[str, Any]:
    """Delete expired private originals for one org (or all orgs); returns the contract counters."""
    org_ids = [org_id] if org_id is not None else _all_org_ids()
    total_deleted = 0
    total_freed = 0
    for current in org_ids:
        deleted, freed = _purge_one_org(current, dry_run=dry_run)
        total_deleted += deleted
        total_freed += freed
        if deleted:
            logger.info(
                "vault: purged {count} expired private document(s) for org {org_id} (dry_run={dry_run})",
                count=deleted,
                org_id=str(current),
                dry_run=dry_run,
            )
    return {
        "deleted_documents": total_deleted,
        "freed_bytes": total_freed,
        "dry_run": dry_run,
        "orgs": len(org_ids),
    }


__all__ = ["PURGE_ACTOR", "PURGE_BATCH_SIZE", "purge_expired_documents"]
