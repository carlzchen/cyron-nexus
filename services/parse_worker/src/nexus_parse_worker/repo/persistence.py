"""Persist one parse result (pages, sections, doc_tables, chunks) and report task statistics.

Everything is upserted by its business key (``(document_id, page_no)`` / ``(document_id, ordinal)``, both
partial-unique ``WHERE is_deleted = 0``), so re-running the task for a ``partial`` document overwrites in
place instead of duplicating rows (contracts/tasks.yaml#parse.parse_document).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from nexus_common.models import Chunk, DocTable, Document, Page, Section
from nexus_parse_worker.repo.chunks import ChunkRepo
from nexus_parse_worker.repo.documents import DocumentRepo
from nexus_parse_worker.repo.pages import PageRepo
from nexus_parse_worker.repo.sections import SectionRepo
from nexus_parse_worker.repo.tables import DocTableRepo
from nexus_parse_worker.service.chunking import ChunkSpec
from nexus_parse_worker.service.pageno import printed_page_offset
from nexus_parse_worker.service.parsers import ParsedDoc, ParsedPage, ParsedTable
from nexus_parse_worker.service.sections import SectionNode

ParseStatus = Literal["parsed", "partial", "failed"]


@dataclass(frozen=True)
class ParseStats:
    """The task result shape fixed by contracts/tasks.yaml#parse.parse_document."""

    document_id: uuid.UUID
    parse_status: ParseStatus
    pages: int
    pages_needing_attention: int
    sections: int
    tables: int
    chunks: int
    embedded: int
    degraded_level: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "document_id": str(self.document_id),
            "parse_status": self.parse_status,
            "pages": self.pages,
            "pages_needing_attention": self.pages_needing_attention,
            "sections": self.sections,
            "tables": self.tables,
            "chunks": self.chunks,
            "embedded": self.embedded,
            "degraded_level": self.degraded_level,
        }


def failed_stats(document_id: uuid.UUID) -> ParseStats:
    return ParseStats(
        document_id=document_id,
        parse_status="failed",
        pages=0,
        pages_needing_attention=0,
        sections=0,
        tables=0,
        chunks=0,
        embedded=0,
        degraded_level=0,
    )


def collect_stats(session: Session, document: Document) -> ParseStats:
    """Statistics for a document another project already parsed (no rows are touched)."""

    def count(model: type[Any], *filters: Any) -> int:
        stmt = select(func.count()).select_from(model).where(*filters)
        return int(session.execute(stmt).scalar_one())

    return ParseStats(
        document_id=document.id,
        parse_status=_parse_status(document.parse_status),
        pages=count(Page, Page.document_id == document.id, Page.is_deleted == 0),
        pages_needing_attention=count(
            Page,
            Page.document_id == document.id,
            Page.is_deleted == 0,
            Page.status == "needs_manual",
        ),
        sections=count(Section, Section.document_id == document.id, Section.is_deleted == 0),
        tables=count(DocTable, DocTable.document_id == document.id, DocTable.is_deleted == 0),
        chunks=count(Chunk, Chunk.document_id == document.id, Chunk.is_deleted == 0),
        embedded=count(
            Chunk,
            Chunk.document_id == document.id,
            Chunk.is_deleted == 0,
            Chunk.embedding.is_not(None),
        ),
        degraded_level=0,
    )


def persist_document(
    session: Session,
    *,
    document: Document,
    parsed: ParsedDoc,
    sections: list[SectionNode],
    chunks: list[ChunkSpec],
    embeddings: Sequence[Sequence[float] | None],
    page_image_keys: Mapping[int, str],
    degraded_level: int,
) -> ParseStats:
    """Write the whole parse result and return the counts the contract asks for."""
    org_id = document.org_id
    offset = printed_page_offset(parsed)
    ocr_pages = {
        page.page_no for page in parsed.pages if page.parser == "mineru" and page.status != "needs_manual"
    }

    page_repo = PageRepo(session)
    for page in parsed.pages:
        text_source, ocr_engine = _page_source(page)
        page_repo.upsert_page(
            {
                "document_id": document.id,
                "org_id": org_id,
                "page_no": page.page_no,
                "text": page.text,
                "text_source": text_source,
                "parser": page.parser,
                "status": page.status,
                "printed_page_no": str(page.page_no + offset) if offset is not None else None,
                "ocr_engine": ocr_engine,
                "image_object_key": page_image_keys.get(page.page_no),
            }
        )

    section_ids: dict[int, uuid.UUID] = {}
    section_repo = SectionRepo(session)
    for node in sections:
        row = section_repo.upsert_section(
            {
                "document_id": document.id,
                "org_id": org_id,
                "ordinal": node.ordinal,
                "level": node.level,
                "title": node.title,
                "path": node.path,
                "kind": node.kind,
                "start_page": node.start_page,
                "end_page": node.end_page,
                "parent_id": section_ids.get(node.parent_ordinal)
                if node.parent_ordinal is not None
                else None,
            }
        )
        section_ids[node.ordinal] = row.id

    page_section = _page_section_map(sections)
    tables = _document_tables(parsed)
    table_repo = DocTableRepo(session)
    for ordinal, table in enumerate(tables):
        section_ordinal = page_section.get(table.page_no)
        table_repo.upsert_table(
            {
                "document_id": document.id,
                "org_id": org_id,
                "ordinal": ordinal,
                "page_start": table.page_no,
                "page_end": table.page_end or table.page_no,
                "header_rows": table.header_rows,
                "cells": table.cells,
                "markdown": table_markdown(table),
                "structure_ok": _structure_ok(table.cells),
                "section_id": section_ids.get(section_ordinal) if section_ordinal is not None else None,
            }
        )

    chunk_repo = ChunkRepo(session)
    embedded = 0
    for spec, vector in zip(chunks, embeddings, strict=True):
        if vector is not None:
            embedded += 1
        chunk_repo.upsert_chunk(
            {
                "document_id": document.id,
                "org_id": org_id,
                "ordinal": spec.ordinal,
                "page_start": spec.page_start,
                "page_end": spec.page_end,
                "is_table": spec.is_table,
                "is_ocr": any(page_no in ocr_pages for page_no in range(spec.page_start, spec.page_end + 1)),
                "text": spec.text,
                "token_count": spec.token_count,
                "bm25_tokens": spec.bm25_tokens,
                "section_id": section_ids.get(spec.section_ordinal)
                if spec.section_ordinal is not None
                else None,
                "embedding": list(vector) if vector is not None else None,
            }
        )

    retire_leftovers(
        session,
        document.id,
        page_nos={page.page_no for page in parsed.pages},
        section_ordinals={node.ordinal for node in sections},
        table_ordinals=set(range(len(tables))),
        chunk_ordinals={spec.ordinal for spec in chunks},
    )

    parse_status: ParseStatus = (
        "partial" if any(page.status == "needs_manual" for page in parsed.pages) else "parsed"
    )
    DocumentRepo(session).update_parse_state(
        document.id, parse_status=parse_status, page_count=len(parsed.pages)
    )

    return ParseStats(
        document_id=document.id,
        parse_status=parse_status,
        pages=len(parsed.pages),
        pages_needing_attention=sum(1 for page in parsed.pages if page.status == "needs_manual"),
        sections=len(sections),
        tables=len(tables),
        chunks=len(chunks),
        embedded=embedded,
        degraded_level=degraded_level,
    )


def retire_leftovers(
    session: Session,
    document_id: uuid.UUID,
    *,
    page_nos: set[int],
    section_ordinals: set[int],
    table_ordinals: set[int],
    chunk_ordinals: set[int],
) -> None:
    """Soft-delete rows from an earlier parse that this parse no longer produced.

    Rows are upserted by business key, so a re-parse that yields fewer pages/sections/tables/chunks would
    otherwise leave the old tail live. Soft delete keeps ids referenced by facts resolvable.
    """
    for model, column, keep in (
        (Page, Page.page_no, page_nos),
        (Section, Section.ordinal, section_ordinals),
        (DocTable, DocTable.ordinal, table_ordinals),
        (Chunk, Chunk.ordinal, chunk_ordinals),
    ):
        statement = update(model).where(model.document_id == document_id, model.is_deleted == 0)
        if keep:
            statement = statement.where(column.not_in(keep))
        session.execute(statement.values(is_deleted=1))


def _parse_status(value: str) -> ParseStatus:
    if value == "failed":
        return "failed"
    if value == "parsed":
        return "parsed"
    return "partial"


def _page_source(page: ParsedPage) -> tuple[str, str | None]:
    """Map the parser actually used to pages.text_source (and ocr_engine when it was OCR)."""
    if page.status == "needs_manual":
        return "none", None
    if page.parser == "mineru":
        return "ocr", "mineru"
    return "text_layer", None


def _page_section_map(sections: list[SectionNode]) -> dict[int, int]:
    mapping: dict[int, int] = {}
    for section in sorted(sections, key=lambda item: item.ordinal):
        for page_no in range(section.start_page, section.end_page + 1):
            mapping[page_no] = section.ordinal
    return mapping


def _document_tables(parsed: ParsedDoc) -> list[ParsedTable]:
    return [table for page in sorted(parsed.pages, key=lambda item: item.page_no) for table in page.tables]


def _structure_ok(cells: list[list[str]]) -> bool:
    """structure_ok = every row has the same number of columns (boundary condition 20)."""
    if not cells:
        return False
    widths = {len(row) for row in cells}
    return len(widths) == 1


def table_markdown(table: ParsedTable) -> str:
    """Markdown rendering used for BM25 and for sending the table to the model."""
    rows = table.cells
    if not rows:
        return ""
    width = max(len(row) for row in rows)
    padded = [list(row) + [""] * (width - len(row)) for row in rows]
    header_rows = max(1, min(table.header_rows, len(padded)))
    lines: list[str] = []
    for index, row in enumerate(padded[:header_rows]):
        lines.append(_markdown_row(row))
        if index == header_rows - 1:
            lines.append(_markdown_row(["---"] * width))
    lines.extend(_markdown_row(row) for row in padded[header_rows:])
    return "\n".join(lines)


def _markdown_row(row: list[str]) -> str:
    return "| " + " | ".join(str(cell).replace("|", "\\|") for cell in row) + " |"
