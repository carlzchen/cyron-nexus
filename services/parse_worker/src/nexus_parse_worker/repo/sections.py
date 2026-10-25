"""Section rows (data-model.md#sections): the document's pre-order section tree."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select

from nexus_common.db import Repository
from nexus_common.models import Section


class SectionRepo(Repository[Section]):
    model = Section

    def upsert_section(self, values: dict[str, Any]) -> Section:
        return self.upsert(["document_id", "ordinal"], values, index_where="is_deleted = 0")

    def list_for_document(self, document_id: uuid.UUID) -> list[Section]:
        stmt = (
            select(Section)
            .where(Section.document_id == document_id, Section.is_deleted == 0)
            .order_by(Section.ordinal)
        )
        return list(self.session.execute(stmt).scalars().all())
