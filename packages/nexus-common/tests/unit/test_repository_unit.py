"""Unit tests for Repository (no database): statement building and actor stamping.

Integration behaviour (RLS, upsert conflicts, rollback) lives in tests/integration/test_db_session.py.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.dialects import postgresql

from nexus_common.context import actor_var
from nexus_common.db import Repository
from nexus_common.models import AuditLog, Entity, ProjectGroup


class GroupRepo(Repository[ProjectGroup]):
    model = ProjectGroup


class EntityRepo(Repository[Entity]):
    model = Entity


class AuditRepo(Repository[AuditLog]):
    model = AuditLog


class _Result:
    def __init__(self, rows: list[Any] | None = None) -> None:
        self._rows = rows or []

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def scalar_one(self) -> Any:
        return self._rows[0] if self._rows else 0

    def one(self) -> Any:
        return self._rows[0]

    def first(self) -> Any:
        return self._rows[0] if self._rows else None

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[Any]:
        return self._rows


class _Session:
    """Records statements; returns canned rows instead of talking to Postgres."""

    def __init__(self, rows: list[Any] | None = None) -> None:
        self.statements: list[Any] = []
        self.added: list[Any] = []
        self.flushed = 0
        self._rows = rows or []

    def execute(self, statement: Any) -> _Result:
        self.statements.append(statement)
        return _Result(self._rows)

    def get(self, model: Any, id_: Any, populate_existing: bool = False) -> Any:
        return model(id=id_)

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    def flush(self) -> None:
        self.flushed += 1

    def refresh(self, obj: Any) -> None:
        pass


def _sql(statement: Any) -> str:
    return str(statement.compile(dialect=postgresql.dialect()))


def test_list_adds_is_deleted_filter_for_soft_deletable_models() -> None:
    session = _Session()
    GroupRepo(session).list()

    where = str(session.statements[-1].whereclause)
    assert "project_groups.is_deleted" in where


def test_list_omits_is_deleted_filter_for_models_without_the_column() -> None:
    session = _Session()
    AuditRepo(session).list()

    assert session.statements[-1].whereclause is None


def test_get_and_count_add_is_deleted_filter() -> None:
    session = _Session()
    repo = GroupRepo(session)

    repo.get(uuid.uuid4())
    assert "is_deleted" in str(session.statements[-1].whereclause)
    repo.count()
    assert "is_deleted" in str(session.statements[-1].whereclause)


def test_list_applies_filters_order_and_window() -> None:
    session = _Session()
    GroupRepo(session).list(
        ProjectGroup.code == "g1", order_by=(ProjectGroup.code.desc(),), offset=5, limit=7
    )

    sql = _sql(session.statements[-1])
    assert "project_groups.code = " in sql
    assert "ORDER BY " in sql
    assert ".code DESC" in sql
    assert "LIMIT " in sql
    assert "OFFSET " in sql


def test_add_fills_activity_stamps_from_context_actor() -> None:
    token = actor_var.set("user:abc")
    try:
        session = _Session()
        row = GroupRepo(session).add(org_id=uuid.uuid4(), code="g", name="Group")
    finally:
        actor_var.reset(token)

    assert row.created_by == "user:abc"
    assert row.updated_by == "user:abc"
    assert session.flushed == 1
    assert session.added == [row]


def test_add_on_append_only_model_sets_created_by_only() -> None:
    token = actor_var.set("svc:ingest")
    try:
        row = AuditRepo(_Session()).add(actor="svc:ingest", action="lookup", target_type="entity")
    finally:
        actor_var.reset(token)

    assert row.created_by == "svc:ingest"
    assert "updated_by" not in AuditLog.__table__.columns


def test_add_keeps_explicit_actor() -> None:
    token = actor_var.set("user:abc")
    try:
        row = GroupRepo(_Session()).add(org_id=uuid.uuid4(), code="g", name="Group", created_by="user:zzz")
    finally:
        actor_var.reset(token)

    assert row.created_by == "user:zzz"


def test_upsert_uses_expression_conflict_target_and_partial_index() -> None:
    session = _Session([type("Row", (), {"id": uuid.uuid4()})()])
    EntityRepo(session).upsert(
        [
            text("COALESCE(org_id, '00000000-0000-0000-0000-000000000000'::uuid)"),
            "uscc",
        ],
        {"kind": "company", "name": "Acme", "uscc": "913100001234567890"},
        index_where="uscc IS NOT NULL AND is_deleted = 0",
    )

    sql = _sql(session.statements[-1])
    assert "ON CONFLICT (COALESCE(org_id, '00000000-0000-0000-0000-000000000000'::uuid), uscc)" in sql
    assert "WHERE uscc IS NOT NULL AND is_deleted = 0" in sql
    assert "DO UPDATE SET" in sql


def test_upsert_update_fields_limits_the_set_clause() -> None:
    session = _Session([type("Row", (), {"id": uuid.uuid4()})()])
    EntityRepo(session).upsert(
        ["uscc"],
        {"kind": "company", "name": "Acme", "uscc": "913100001234567890"},
        update_fields=["name"],
    )

    sql = _sql(session.statements[-1])
    set_clause = sql.split("DO UPDATE SET", 1)[1].split("RETURNING", 1)[0]
    assert "name =" in set_clause
    assert "kind =" not in set_clause
    assert "created_by" not in set_clause


def test_upsert_never_rewrites_creation_audit_by_default() -> None:
    session = _Session([type("Row", (), {"id": uuid.uuid4()})()])
    EntityRepo(session).upsert(
        ["uscc"],
        {"kind": "company", "name": "Acme", "uscc": "913100001234567890"},
    )

    sql = _sql(session.statements[-1])
    set_clause = sql.split("DO UPDATE SET", 1)[1].split("RETURNING", 1)[0]
    assert "created_by" not in set_clause
    assert "name =" in set_clause
