"""OCR rows: one ``ocr_runs`` row per attempt and the final OCR metadata on ``pages``.

``ocr_runs`` is unique on ``(document_id, page_no, engine)`` for live rows, so a re-parse soft-deletes the old
attempts before inserting the new chain (planning/data-model-m2m4.md#ocr_runs).
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import update

from nexus_common.context import actor_var
from nexus_common.db import Repository
from nexus_common.models import Chunk, OcrRun, Page


class OcrRunRepo(Repository[OcrRun]):
    model = OcrRun

    def retire_for_document(self, document_id: uuid.UUID) -> None:
        """Soft-delete every live attempt of a document before writing the new chain."""
        self.session.execute(
            update(OcrRun)
            .where(OcrRun.document_id == document_id, OcrRun.is_deleted == 0)
            .values(is_deleted=1, updated_by=actor_var.get())
        )

    def add_run(
        self,
        *,
        document_id: uuid.UUID,
        org_id: uuid.UUID | None,
        page_no: int,
        engine: str,
        status: str,
        confidence: float | None,
        duration_ms: int,
        table_structure_ok: bool | None,
        error: str | None,
    ) -> OcrRun:
        return self.add(
            document_id=document_id,
            org_id=org_id,
            page_no=page_no,
            engine=engine,
            status=status,
            confidence=Decimal(str(confidence)) if confidence is not None else None,
            duration_ms=duration_ms,
            table_structure_ok=table_structure_ok,
            error=error,
        )


class PageOcrRepo(Repository[Page]):
    model = Page

    def update_ocr(
        self,
        document_id: uuid.UUID,
        page_no: int,
        *,
        status: str,
        text_source: str,
        ocr_engine: str | None,
        ocr_confidence: float | None,
        ocr_chain: list[dict[str, Any]],
    ) -> None:
        self.session.execute(
            update(Page)
            .where(Page.document_id == document_id, Page.page_no == page_no, Page.is_deleted == 0)
            .values(
                status=status,
                text_source=text_source,
                ocr_engine=ocr_engine,
                ocr_confidence=Decimal(str(ocr_confidence)) if ocr_confidence is not None else None,
                ocr_chain=ocr_chain,
                updated_by=actor_var.get(),
            )
        )

    def mark_chunks_ocr(self, document_id: uuid.UUID, page_no: int) -> None:
        """Chunks spanning an OCR page must carry ``is_ocr`` (spec 11.4), including EasyOCR pages."""
        self.session.execute(
            update(Chunk)
            .where(
                Chunk.document_id == document_id,
                Chunk.is_deleted == 0,
                Chunk.page_start <= page_no,
                Chunk.page_end >= page_no,
            )
            .values(is_ocr=True, updated_by=actor_var.get())
        )
