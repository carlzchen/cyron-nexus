"""doc_tables rows (data-model.md#doc_tables): structured cells plus the markdown used for BM25/LLM."""

from __future__ import annotations

from typing import Any

from nexus_common.db import Repository
from nexus_common.models import DocTable


class DocTableRepo(Repository[DocTable]):
    model = DocTable

    def upsert_table(self, values: dict[str, Any]) -> DocTable:
        return self.upsert(["document_id", "ordinal"], values, index_where="is_deleted = 0")
