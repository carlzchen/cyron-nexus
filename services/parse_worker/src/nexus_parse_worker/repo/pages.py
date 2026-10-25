"""Page rows (data-model.md#pages): one row per PDF page, upserted by (document_id, page_no)."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select

from nexus_common.db import Repository
from nexus_common.models import Page


class PageRepo(Repository[Page]):
    model = Page

    def upsert_page(self, values: dict[str, Any]) -> Page:
        return self.upsert(["document_id", "page_no"], values, index_where="is_deleted = 0")

    def list_for_document(self, document_id: uuid.UUID) -> list[Page]:
        stmt = (
            select(Page).where(Page.document_id == document_id, Page.is_deleted == 0).order_by(Page.page_no)
        )
        return list(self.session.execute(stmt).scalars().all())
