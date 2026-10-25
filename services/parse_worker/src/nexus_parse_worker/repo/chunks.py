"""Chunk rows (data-model.md#chunks): retrieval chunks, BM25 tokens and optional bge-m3 embedding."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select

from nexus_common.db import Repository
from nexus_common.models import Chunk


class ChunkRepo(Repository[Chunk]):
    model = Chunk

    def upsert_chunk(self, values: dict[str, Any]) -> Chunk:
        return self.upsert(["document_id", "ordinal"], values, index_where="is_deleted = 0")

    def count_embedded(self, document_id: uuid.UUID) -> int:
        """Chunks that actually have a bge-m3 vector (model-server degradation leaves embedding NULL)."""
        stmt = (
            select(func.count())
            .select_from(Chunk)
            .where(
                Chunk.document_id == document_id,
                Chunk.is_deleted == 0,
                Chunk.embedding.is_not(None),
            )
        )
        return int(self.session.execute(stmt).scalar_one())
