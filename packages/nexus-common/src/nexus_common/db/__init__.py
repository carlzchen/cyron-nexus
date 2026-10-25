"""Database access (architecture.md 4.3).

session_scope / Repository are worker-owned (task common-db); migrate is planner-owned.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any

from sqlalchemy import Engine, create_engine, func, select, text, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from nexus_common.config import get_settings
from nexus_common.context import actor_var
from nexus_common.models import Base

_ENGINE: Engine | None = None


def _get_engine() -> Engine:
    """Process-level engine singleton (one pool per process)."""
    global _ENGINE
    if _ENGINE is None:
        settings = get_settings()
        _ENGINE = create_engine(settings.database_url, pool_pre_ping=True, pool_size=5)
    return _ENGINE


def reset_engine() -> None:
    """Forget (and dispose) the process-level engine.

    Tests call this after `get_settings.cache_clear()` so the next session picks up the new
    `NEXUS_DATABASE_URL` instead of reusing a pool pointed at the previous database.
    """
    global _ENGINE
    engine, _ENGINE = _ENGINE, None
    if engine is not None:
        engine.dispose()


@contextmanager
def session_scope(org_id: uuid.UUID | None) -> Iterator[Session]:
    """Open a transaction on the app engine (settings.database_url), run SET LOCAL app.org_id
    (empty string when org_id is None), yield the Session, commit on success, rollback on error."""
    # expire_on_commit=False: callers routinely return rows read inside the scope (e.g. after commit in a
    # gateway handler); the RLS transaction is still committed/rolled back exactly as documented.
    session = Session(_get_engine(), expire_on_commit=False)
    try:
        # SET LOCAL via set_config(is_local=true): scoped to this transaction, so a pooled connection never
        # leaks an org id into the next request. The empty string means "platform session" (RLS sees NULL).
        session.execute(select(func.set_config("app.org_id", str(org_id) if org_id else "", True)))
        yield session
        session.commit()
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()


def _clause(value: Any) -> Any:
    """Accept either SQLAlchemy expressions or raw SQL text (contract/DDL snippets are strings)."""
    return text(value) if isinstance(value, str) else value


def _literal_predicate(value: Any) -> Any:
    """ON CONFLICT ... WHERE must reach Postgres as literal SQL.

    With a bind parameter (``is_deleted = $7``) a prepared statement's generic plan cannot infer the partial
    unique index, which fails from roughly the 11th execution on one connection (psycopg prepare_threshold 5 +
    Postgres plan cache 5). Expressions are therefore compiled with their values inlined.
    """
    if isinstance(value, str):
        return text(value)
    sql = value.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True, "include_table": False}
    )
    return text(str(sql))


class Repository[M: Base]:
    """Base repository. Always filters is_deleted = 0; fills created_by/updated_by from context actor."""

    model: type[M]

    def __init__(self, session: Session) -> None:
        self.session = session

    @property
    def _columns(self) -> tuple[str, ...]:
        return tuple(self.model.__table__.columns.keys())

    def _column(self, name: str) -> Any:
        return getattr(self.model, name)

    def _not_deleted(self) -> Any:
        """is_deleted = 0 clause, or None for append-only tables that have no such column."""
        if "is_deleted" in self._columns:
            return self._column("is_deleted") == 0
        return None

    def _audited(self, values: dict[str, Any]) -> dict[str, Any]:
        actor = actor_var.get()
        if "created_by" in self._columns and "created_by" not in values:
            values["created_by"] = actor
        if "updated_by" in self._columns and "updated_by" not in values:
            values["updated_by"] = actor
        return values

    def get(self, id_: uuid.UUID) -> M | None:
        stmt = select(self.model).where(self._column("id") == id_)
        not_deleted = self._not_deleted()
        if not_deleted is not None:
            stmt = stmt.where(not_deleted)
        return self.session.execute(stmt).scalar_one_or_none()

    def list(
        self, *filters: Any, order_by: Sequence[Any] = (), offset: int = 0, limit: int | None = None
    ) -> list[M]:
        # limit=None returns every row: a silent default cap truncated rule results in wave 2 (review X10).
        stmt = select(self.model).where(*filters)
        not_deleted = self._not_deleted()
        if not_deleted is not None:
            stmt = stmt.where(not_deleted)
        if order_by:
            stmt = stmt.order_by(*order_by)
        stmt = stmt.offset(offset)
        if limit is not None:
            stmt = stmt.limit(limit)
        return list(self.session.execute(stmt).scalars().all())

    def count(self, *filters: Any) -> int:
        stmt = select(func.count()).select_from(self.model).where(*filters)
        not_deleted = self._not_deleted()
        if not_deleted is not None:
            stmt = stmt.where(not_deleted)
        return int(self.session.execute(stmt).scalar_one())

    def add(self, **values: Any) -> M:
        row = self._audited(dict(values))
        obj = self.model(**row)
        self.session.add(obj)
        self.session.flush()
        self.session.refresh(obj)
        return obj

    def upsert(
        self,
        index_elements: Sequence[str],
        values: dict[str, Any],
        index_where: Any = None,
        update_fields: Sequence[str] | None = None,
    ) -> M:
        """INSERT ... ON CONFLICT (index_elements) [WHERE index_where] DO UPDATE; returns the row."""
        row = self._audited(dict(values))
        stmt: Any = pg_insert(self.model).values(**row)
        if update_fields is None:
            # Never rewrite the creation audit trail on an existing row.
            update_cols = [c for c in row if c not in ("created_by", "created_at")]
        else:
            update_cols = list(update_fields)
        if not update_cols:
            raise ValueError("upsert needs at least one column to update")
        set_: dict[str, Any] = {c: getattr(stmt.excluded, c) for c in update_cols}
        conflict: dict[str, Any] = {"index_elements": list(index_elements)}
        if index_where is not None:
            conflict["index_where"] = _literal_predicate(index_where)
        stmt = stmt.on_conflict_do_update(set_=set_, **conflict).returning(*self.model.__table__.c)
        result = self.session.execute(stmt).one()
        obj = self.session.get(self.model, result.id, populate_existing=True)
        if obj is None:  # pragma: no cover - RETURNING just produced it
            raise LookupError(f"{self.model.__name__} disappeared after upsert")
        return obj

    def soft_delete(self, id_: uuid.UUID) -> bool:
        if "is_deleted" not in self._columns:
            raise TypeError(f"{self.model.__name__} has no is_deleted column")
        values: dict[str, Any] = {"is_deleted": 1}
        if "updated_by" in self._columns:
            values["updated_by"] = actor_var.get()
        stmt = (
            update(self.model)
            .where(self._column("id") == id_, self._column("is_deleted") == 0)
            .values(**values)
            .returning(self.model.__table__.c.id)
        )
        return self.session.execute(stmt).first() is not None
