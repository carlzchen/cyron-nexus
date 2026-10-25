"""Document rows: reading the task's document and advancing its parse state (data-model.md#documents)."""

from __future__ import annotations

import uuid

from sqlalchemy import update

from nexus_common.context import actor_var
from nexus_common.db import Repository
from nexus_common.models import Document


class DocumentRepo(Repository[Document]):
    model = Document

    def update_parse_state(self, document_id: uuid.UUID, *, parse_status: str, page_count: int) -> None:
        """`pending/parsing -> parsed/partial/failed` (data-model.md#documents)."""
        self.session.execute(
            update(Document)
            .where(Document.id == document_id, Document.is_deleted == 0)
            .values(
                parse_status=parse_status,
                page_count=page_count,
                updated_by=actor_var.get(),
            )
        )
