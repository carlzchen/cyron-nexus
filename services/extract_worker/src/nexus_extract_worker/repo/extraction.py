"""Repository helpers for extraction runs and facts.

Public documents are processed in a platform session (`session_scope(None)`) so their derived rows
carry `org_id IS NULL`; private documents stay in the institution session. `extraction_runs` is a
strict-org table, therefore it is always written through the task's institution session.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from nexus_common.db import Repository
from nexus_common.models import DocTable, Document, ExtractionRun, Fact, Page, Section
from nexus_extract_worker.service.merge import MergedFact


class _DocumentRepo(Repository[Document]):
    model = Document


class _ExtractionRunRepo(Repository[ExtractionRun]):
    model = ExtractionRun


class _FactRepo(Repository[Fact]):
    model = Fact


@dataclass(slots=True)
class ExtractionContext:
    """Everything needed to route a document's sections into extraction chunks."""

    document: Document
    pages: dict[int, str]
    ocr_pages: set[int]
    sections: list[Section]
    tables: list[DocTable]
    #: pages + table text, for quote verification (filled lazily by tasks._verify_pages).
    verify_pages: dict[int, str] = field(default_factory=dict)


def get_document(session: Session, document_id: uuid.UUID) -> Document | None:
    return _DocumentRepo(session).get(document_id)


def has_succeeded_run(
    session: Session, *, document_id: uuid.UUID, fact_kind: str, prompt_version: str
) -> bool:
    """A document × kind × prompt_version pair is extracted once (contracts/tasks.yaml).

    Runs that saw no chunks don't count: they made no LLM call, and the document may since have
    been re-chunked or reclassified (a 公开发行说明书 stored as ``other`` got 0 prospectus chunks).
    """
    stmt = (
        select(ExtractionRun.id)
        .where(
            ExtractionRun.document_id == document_id,
            ExtractionRun.fact_kind == fact_kind,
            ExtractionRun.prompt_version == prompt_version,
            ExtractionRun.status == "succeeded",
            ExtractionRun.chunk_count > 0,
            ExtractionRun.is_deleted == 0,
        )
        .limit(1)
    )
    return session.execute(stmt).first() is not None


def start_run(
    session: Session,
    *,
    org_id: uuid.UUID,
    project_id: uuid.UUID,
    document_id: uuid.UUID,
    fact_kind: str,
    model: str,
    prompt_version: str,
) -> ExtractionRun:
    return _ExtractionRunRepo(session).add(
        org_id=org_id,
        project_id=project_id,
        document_id=document_id,
        fact_kind=fact_kind,
        model=model,
        prompt_version=prompt_version,
        chunk_count=0,
        status="running",
        degraded_level=0,
    )


def finish_run(
    session: Session, *, run_id: uuid.UUID, status: str, chunk_count: int, degraded_level: int
) -> None:
    session.execute(
        update(ExtractionRun)
        .where(ExtractionRun.id == run_id)
        .values(
            status=status,
            chunk_count=chunk_count,
            degraded_level=degraded_level,
            finished_at=func.now(),
        )
    )


def load_context(session: Session, document_id: uuid.UUID) -> ExtractionContext | None:
    document = get_document(session, document_id)
    if document is None:
        return None
    pages = list(
        session.execute(
            select(Page).where(Page.document_id == document_id, Page.is_deleted == 0).order_by(Page.page_no)
        )
        .scalars()
        .all()
    )
    sections = list(
        session.execute(
            select(Section)
            .where(Section.document_id == document_id, Section.is_deleted == 0)
            .order_by(Section.ordinal)
        )
        .scalars()
        .all()
    )
    tables = list(
        session.execute(
            select(DocTable)
            .where(DocTable.document_id == document_id, DocTable.is_deleted == 0)
            .order_by(DocTable.ordinal)
        )
        .scalars()
        .all()
    )
    return ExtractionContext(
        document=document,
        pages={int(page.page_no): page.text_ for page in pages},
        ocr_pages={int(page.page_no) for page in pages if page.text_source == "ocr"},
        sections=sections,
        tables=tables,
    )


def retire_facts_of_other_runs(
    session: Session, *, document_id: uuid.UUID, fact_kind: str, keep_run_id: uuid.UUID
) -> int:
    """Soft-delete live facts of `document_id`/`fact_kind` written by any other extraction run."""
    result = session.execute(
        update(Fact)
        .where(
            Fact.document_id == document_id,
            Fact.kind == fact_kind,
            Fact.extraction_run_id != keep_run_id,
            Fact.is_deleted == 0,
        )
        .values(is_deleted=1)
    )
    return int(getattr(result, "rowcount", 0) or 0)


def write_facts(
    session: Session,
    *,
    extraction_run_id: uuid.UUID,
    document_id: uuid.UUID,
    document_org_id: uuid.UUID | None,
    facts: Sequence[MergedFact],
) -> list[Fact]:
    """Persist merged facts. `org_id` must equal `documents.org_id` (enforce_doc_org trigger)."""
    repository = _FactRepo(session)
    written: list[Fact] = []
    for fact in facts:
        payload = _json_payload(fact.payload)
        similarity = Decimal(str(fact.similarity)) if fact.similarity is not None else None
        written.append(
            repository.add(
                document_id=document_id,
                extraction_run_id=extraction_run_id,
                kind=fact.kind,
                payload=payload,
                quote=fact.quote,
                page_start=fact.page_start,
                page_end=fact.page_end,
                verify_status=fact.verify_status,
                similarity=similarity,
                conflict=fact.conflict,
                merge_key=fact.merge_key,
                org_id=document_org_id,
            )
        )
    return written


def _json_payload(value: Any) -> Any:
    """Convert Decimals (if a prompt ever returns them) into contract decimal strings."""
    if isinstance(value, Decimal):
        return format(value.normalize(), "f")
    if isinstance(value, dict):
        return {str(key): _json_payload(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_payload(item) for item in value]
    return value
