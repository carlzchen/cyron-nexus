"""Data access for private-document extraction (T54).

Private documents are only visible in their institution session. Every function in this module is
called by the task inside `session_scope(org_id)`; there is deliberately no platform-scope path.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from nexus_common.db import Repository
from nexus_common.models import DocTable, Document, ExtractionRun, ModelRoute, ModelVersion, Page, Section
from nexus_extract_worker.repo import extraction as extraction_repo
from nexus_extract_worker.service.merge import MergedFact


class _DocumentRepo(Repository[Document]):
    model = Document


class _ExtractionRunRepo(Repository[ExtractionRun]):
    model = ExtractionRun


@dataclass(slots=True, frozen=True)
class PageInfo:
    """OCR metadata of one page (pages.text_source / status / ocr_confidence)."""

    ocr: bool
    low_confidence: bool
    ocr_confidence: Decimal | None = None


@dataclass(slots=True)
class PrivateContext:
    """Pages, tables and OCR metadata of one private document."""

    document: Document
    pages: dict[int, str]
    page_info: dict[int, PageInfo]
    sections: list[Section]
    tables: list[DocTable]
    verify_pages: dict[int, str] = field(default_factory=dict)


def get_document(session: Session, document_id: uuid.UUID) -> Document | None:
    """Load a private document in the institution session (RLS hides other orgs' rows)."""
    return _DocumentRepo(session).get(document_id)


def load_context(session: Session, document_id: uuid.UUID) -> PrivateContext | None:
    """Load the extraction context plus per-page OCR metadata."""
    base = extraction_repo.load_context(session, document_id)
    if base is None:
        return None
    rows = session.execute(
        select(Page.page_no, Page.text_source, Page.status, Page.ocr_confidence).where(
            Page.document_id == document_id, Page.is_deleted == 0
        )
    ).all()
    page_info = {
        int(page_no): PageInfo(
            ocr=text_source == "ocr",
            low_confidence=status == "low_confidence",
            ocr_confidence=Decimal(str(confidence)) if confidence is not None else None,
        )
        for page_no, text_source, status, confidence in rows
    }
    return PrivateContext(
        document=base.document,
        pages=base.pages,
        page_info=page_info,
        sections=base.sections,
        tables=base.tables,
    )


def local_model_version_id(session: Session, model: str) -> uuid.UUID | None:
    """`model_versions.id` of the local extract model (model_routes extract/private first)."""
    routed = session.execute(
        select(ModelRoute.primary_model_id).where(
            ModelRoute.purpose == "extract",
            ModelRoute.data_class == "private",
            ModelRoute.is_deleted == 0,
        )
    ).scalar_one_or_none()
    if routed is not None:
        available = session.execute(
            select(ModelVersion.id).where(
                ModelVersion.id == routed,
                ModelVersion.provider == "vllm",
                ModelVersion.status == "available",
                ModelVersion.is_deleted == 0,
            )
        ).scalar_one_or_none()
        if available is not None:
            return available

    name = model.rsplit("/", maxsplit=1)[-1]
    return session.execute(
        select(ModelVersion.id)
        .where(
            ModelVersion.provider == "vllm",
            ModelVersion.status == "available",
            ModelVersion.is_deleted == 0,
            ModelVersion.model_name.in_([name, model]),
        )
        .order_by(ModelVersion.created_at.desc())
        .limit(1)
    ).scalar_one_or_none()


def start_run(
    session: Session,
    *,
    org_id: uuid.UUID,
    project_id: uuid.UUID,
    document_id: uuid.UUID,
    fact_kind: str,
    model: str,
    model_version_id: uuid.UUID | None,
    prompt_version: str,
) -> ExtractionRun:
    return _ExtractionRunRepo(session).add(
        org_id=org_id,
        project_id=project_id,
        document_id=document_id,
        fact_kind=fact_kind,
        model=model,
        model_version_id=model_version_id,
        prompt_version=prompt_version,
        chunk_count=0,
        status="running",
        degraded_level=0,
    )


def finish_run(
    session: Session, *, run_id: uuid.UUID, status: str, chunk_count: int, degraded_level: int
) -> None:
    extraction_repo.finish_run(
        session, run_id=run_id, status=status, chunk_count=chunk_count, degraded_level=degraded_level
    )


def retire_other_facts(
    session: Session, *, document_id: uuid.UUID, fact_kind: str, keep_run_id: uuid.UUID
) -> int:
    """A re-extraction replaces the document's older facts of the same kind."""
    return extraction_repo.retire_facts_of_other_runs(
        session, document_id=document_id, fact_kind=fact_kind, keep_run_id=keep_run_id
    )


def write_facts(
    session: Session,
    *,
    extraction_run_id: uuid.UUID,
    document_id: uuid.UUID,
    document_org_id: uuid.UUID,
    facts: Sequence[MergedFact],
) -> list[Any]:
    """Persist private facts with `org_id = documents.org_id` (never the platform scope)."""
    return extraction_repo.write_facts(
        session,
        extraction_run_id=extraction_run_id,
        document_id=document_id,
        document_org_id=document_org_id,
        facts=facts,
    )
