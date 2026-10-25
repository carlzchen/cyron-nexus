"""Database access (architecture.md 4.3).

session_scope / Repository are worker-owned (task common-db); migrate is planner-owned.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any

from sqlalchemy.orm import Session

from nexus_common.models import Base


@contextmanager
def session_scope(org_id: uuid.UUID | None) -> Iterator[Session]:
    """Open a transaction on the app engine (settings.database_url), run SET LOCAL app.org_id
    (empty string when org_id is None), yield the Session, commit on success, rollback on error."""
    raise NotImplementedError("task common-db")
    yield  # pragma: no cover


class Repository[M: Base]:
    """Base repository. Always filters is_deleted = 0; fills created_by/updated_by from context actor."""

    model: type[M]

    def __init__(self, session: Session) -> None:
        self.session = session

    def get(self, id_: uuid.UUID) -> M | None:
        raise NotImplementedError("task common-db")

    def list(self, *filters: Any, order_by: Sequence[Any] = (), offset: int = 0, limit: int = 100) -> list[M]:
        raise NotImplementedError("task common-db")

    def count(self, *filters: Any) -> int:
        raise NotImplementedError("task common-db")

    def add(self, **values: Any) -> M:
        raise NotImplementedError("task common-db")

    def upsert(
        self,
        index_elements: Sequence[str],
        values: dict[str, Any],
        index_where: Any = None,
        update_fields: Sequence[str] | None = None,
    ) -> M:
        """INSERT ... ON CONFLICT (index_elements) [WHERE index_where] DO UPDATE; returns the row."""
        raise NotImplementedError("task common-db")

    def soft_delete(self, id_: uuid.UUID) -> bool:
        raise NotImplementedError("task common-db")
