"""Integration tests for nexus_common.db: RLS session scope, Repository semantics, upsert, rollback."""

from __future__ import annotations

import uuid

import psycopg
import pytest
from sqlalchemy import text

from nexus_common.context import task_context
from nexus_common.db import Repository, reset_engine, session_scope
from nexus_common.models import AuditLog, Entity, ProjectGroup

pytestmark = pytest.mark.integration


class GroupRepo(Repository[ProjectGroup]):
    model = ProjectGroup


class EntityRepo(Repository[Entity]):
    model = Entity


class AuditRepo(Repository[AuditLog]):
    model = AuditLog


def _dsn(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


@pytest.fixture(scope="module", autouse=True)
def _fresh_engine(pg_urls: dict[str, str]) -> None:
    """pg_urls points NEXUS_DATABASE_URL at the container and clears the settings cache."""
    reset_engine()
    yield
    reset_engine()


@pytest.fixture
def orgs(pg_urls: dict[str, str]) -> tuple[uuid.UUID, uuid.UUID]:
    a, b = uuid.uuid4(), uuid.uuid4()
    # orgs has no RLS and nexus_app only has SELECT -> seed with the owner role.
    with psycopg.connect(_dsn(pg_urls["owner"]), autocommit=True) as c:
        for o in (a, b):
            c.execute(
                "INSERT INTO orgs(id,code,name,kind,created_by,updated_by) VALUES (%s,%s,'n','broker','t','t')",
                (o, f"o-{o.hex[:8]}"),
            )
    return a, b


def _code() -> str:
    return f"g-{uuid.uuid4().hex[:10]}"


def test_ac1_list_only_returns_current_org_rows(
    pg_urls: dict[str, str], orgs: tuple[uuid.UUID, uuid.UUID]
) -> None:
    a, b = orgs
    code_a, code_b = _code(), _code()
    with session_scope(a) as s:
        GroupRepo(s).add(org_id=a, code=code_a, name="Group A")
    with session_scope(b) as s:
        GroupRepo(s).add(org_id=b, code=code_b, name="Group B")

    with session_scope(a) as s:
        repo = GroupRepo(s)
        assert [g.code for g in repo.list()] == [code_a]
        assert repo.count() == 1


def test_ac2_soft_deleted_rows_hidden_from_get_list_count(
    pg_urls: dict[str, str], orgs: tuple[uuid.UUID, uuid.UUID]
) -> None:
    a, _ = orgs
    code = _code()
    with session_scope(a) as s:
        row_id = GroupRepo(s).add(org_id=a, code=code, name="Doomed").id

    with session_scope(a) as s:
        assert GroupRepo(s).soft_delete(row_id) is True

    with session_scope(a) as s:
        repo = GroupRepo(s)
        assert repo.get(row_id) is None
        assert repo.list(ProjectGroup.code == code) == []
        assert repo.count(ProjectGroup.code == code) == 0

    # The row is flagged, not physically deleted.
    with psycopg.connect(_dsn(pg_urls["app"])) as c:
        c.execute("SELECT set_config('app.org_id', %s, true)", (str(a),))
        assert c.execute("SELECT is_deleted FROM project_groups WHERE id = %s", (row_id,)).fetchone() == (1,)


def test_ac3_add_stamps_created_by_and_updated_by_from_actor(
    pg_urls: dict[str, str], orgs: tuple[uuid.UUID, uuid.UUID]
) -> None:
    a, _ = orgs
    code = _code()
    with task_context(a, "user:abc"):
        with session_scope(a) as s:
            row = GroupRepo(s).add(org_id=a, code=code, name="Stamped")
            assert row.created_by == "user:abc"
            assert row.updated_by == "user:abc"

    with session_scope(a) as s:
        stored = GroupRepo(s).list(ProjectGroup.code == code)[0]
        assert (stored.created_by, stored.updated_by) == ("user:abc", "user:abc")


def test_ac4_platform_upsert_conflicts_on_partial_expression_index(
    pg_urls: dict[str, str],
) -> None:
    uscc = "913100001234567890"
    with session_scope(None) as s:
        existing_id = EntityRepo(s).add(kind="company", name="Acme Ltd", uscc=uscc).id

    with session_scope(None) as s:
        repo = EntityRepo(s)
        merged = repo.upsert(
            [text("COALESCE(org_id, '00000000-0000-0000-0000-000000000000'::uuid)"), "uscc"],
            {"kind": "company", "name": "Acme Limited", "uscc": uscc},
            index_where=text("uscc IS NOT NULL AND is_deleted = 0"),
        )
        assert merged.id == existing_id
        assert merged.name == "Acme Limited"
        assert repo.count(Entity.uscc == uscc) == 1

    with psycopg.connect(_dsn(pg_urls["owner"]), autocommit=True) as c:
        assert c.execute("SELECT count(*) FROM entities WHERE uscc = %s", (uscc,)).fetchone() == (1,)


def test_ac4_upsert_accepts_index_where_as_sql_text(
    pg_urls: dict[str, str],
) -> None:
    uscc = "913100001234567891"
    with session_scope(None) as s:
        existing_id = EntityRepo(s).add(kind="company", name="Beta", uscc=uscc).id

    with session_scope(None) as s:
        row = EntityRepo(s).upsert(
            [text("COALESCE(org_id, '00000000-0000-0000-0000-000000000000'::uuid)"), "uscc"],
            {"kind": "company", "name": "Beta", "uscc": uscc},
            index_where="uscc IS NOT NULL AND is_deleted = 0",
            update_fields=["name"],
        )
        assert row.id == existing_id


def _add_group_then_fail(org: uuid.UUID, code: str) -> None:
    with session_scope(org) as s:
        GroupRepo(s).add(org_id=org, code=code, name="Never")
        raise RuntimeError("boom")


def test_ac5_exception_in_session_scope_rolls_back(
    pg_urls: dict[str, str], orgs: tuple[uuid.UUID, uuid.UUID]
) -> None:
    a, _ = orgs
    code = _code()
    with pytest.raises(RuntimeError, match="boom"):
        _add_group_then_fail(a, code)

    with session_scope(a) as s:
        assert GroupRepo(s).count(ProjectGroup.code == code) == 0


def test_edge_platform_session_has_empty_org_and_sees_no_org_rows(
    pg_urls: dict[str, str], orgs: tuple[uuid.UUID, uuid.UUID]
) -> None:
    a, _ = orgs
    with session_scope(a) as s:
        GroupRepo(s).add(org_id=a, code=_code(), name="Private")

    with session_scope(None) as s:
        assert s.execute(text("SELECT current_setting('app.org_id', true)")).scalar_one() == ""
        repo = GroupRepo(s)
        assert repo.list() == []
        assert repo.count() == 0


def test_edge_append_only_model_is_listed_without_is_deleted_filter(
    pg_urls: dict[str, str],
) -> None:
    action = f"lookup-{uuid.uuid4().hex[:10]}"
    with session_scope(None) as s:
        repo = AuditRepo(s)
        repo.add(actor="svc:t", action=action, target_type="entity", result="ok")
        repo.add(actor="svc:t", action=action, target_type="entity", result="ok")

    with session_scope(None) as s:
        repo = AuditRepo(s)
        rows = repo.list(AuditLog.action == action)
        assert len(rows) == 2
        assert repo.count(AuditLog.action == action) == 2


def test_edge_soft_delete_unknown_id_returns_false(
    pg_urls: dict[str, str], orgs: tuple[uuid.UUID, uuid.UUID]
) -> None:
    a, _ = orgs
    with session_scope(a) as s:
        assert GroupRepo(s).soft_delete(uuid.uuid4()) is False


def test_reset_engine_rebuilds_a_working_engine(
    pg_urls: dict[str, str], orgs: tuple[uuid.UUID, uuid.UUID]
) -> None:
    a, _ = orgs
    with session_scope(a) as s:
        assert s.execute(text("SELECT 1")).scalar_one() == 1

    reset_engine()

    with session_scope(a) as s:
        assert s.execute(text("SELECT 1")).scalar_one() == 1
