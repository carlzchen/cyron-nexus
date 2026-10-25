"""Planner-owned: schema security invariants from review-board round 1 (S2, S3)."""

import uuid

import psycopg
import pytest

pytestmark = pytest.mark.integration


def _dsn(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


def _org(c: psycopg.Connection, org: uuid.UUID) -> None:
    c.execute("SELECT set_config('app.org_id', %s, true)", (str(org),))


@pytest.fixture
def two_orgs(pg_urls: dict[str, str]) -> tuple[uuid.UUID, uuid.UUID]:
    a, b = uuid.uuid4(), uuid.uuid4()
    # orgs has no RLS and the app role has SELECT only -> insert via owner
    with psycopg.connect(_dsn(pg_urls["owner"]), autocommit=True) as c:
        for o in (a, b):
            c.execute(
                "INSERT INTO orgs(id,code,name,kind,created_by,updated_by) VALUES (%s,%s,'n','broker','t','t')",
                (o, f"o-{o.hex[:8]}"),
            )
    return a, b


def test_roles_are_not_superuser(pg_urls: dict[str, str]) -> None:
    with psycopg.connect(_dsn(pg_urls["owner"])) as c:
        rows = dict(
            c.execute(
                "SELECT rolname, rolsuper OR rolbypassrls FROM pg_roles "
                "WHERE rolname IN ('nexus_owner','nexus_app')"
            ).fetchall()
        )
    assert rows == {"nexus_owner": False, "nexus_app": False}


def test_strict_tables_isolate_orgs(pg_urls: dict[str, str], two_orgs: tuple[uuid.UUID, uuid.UUID]) -> None:
    a, b = two_orgs
    with psycopg.connect(_dsn(pg_urls["app"])) as c:
        for o in (a, b):
            _org(c, o)
            c.execute(
                "INSERT INTO project_groups(org_id,code,name,created_by,updated_by) VALUES (%s,'g','g','t','t')",
                (o,),
            )
        _org(c, a)
        assert {r[0] for r in c.execute("SELECT org_id FROM project_groups")} == {a}


def test_org_session_cannot_write_public_rows(
    pg_urls: dict[str, str], two_orgs: tuple[uuid.UUID, uuid.UUID]
) -> None:
    a, _ = two_orgs
    with psycopg.connect(_dsn(pg_urls["app"])) as c:
        _org(c, a)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("INSERT INTO entities(kind,name,created_by,updated_by) VALUES ('company','X','t','t')")


def test_platform_writes_public_and_org_cannot_update_it(
    pg_urls: dict[str, str], two_orgs: tuple[uuid.UUID, uuid.UUID]
) -> None:
    a, _ = two_orgs
    with psycopg.connect(_dsn(pg_urls["app"])) as c:
        eid = c.execute(
            "INSERT INTO entities(kind,name,created_by,updated_by) VALUES ('company','Pub','svc:t','svc:t') RETURNING id"
        ).fetchone()[0]
        c.commit()
        _org(c, a)
        assert c.execute("SELECT name FROM entities WHERE id=%s", (eid,)).fetchone() == ("Pub",)
        c.execute("UPDATE entities SET name='hacked' WHERE id=%s", (eid,))
        c.commit()
        assert c.execute("SELECT name FROM entities WHERE id=%s", (eid,)).fetchone() == ("Pub",)


def test_derived_rows_must_match_document_org(
    pg_urls: dict[str, str], two_orgs: tuple[uuid.UUID, uuid.UUID]
) -> None:
    a, _ = two_orgs
    sha = uuid.uuid4().hex * 2
    with psycopg.connect(_dsn(pg_urls["app"])) as c:
        _org(c, a)
        did = c.execute(
            "INSERT INTO documents(org_id,source,doc_type,title,object_key,sha256,mime_type,created_by,updated_by) "
            "VALUES (%s,'upload','contract','c','k',%s,'application/pdf','t','t') RETURNING id",
            (a, sha),
        ).fetchone()[0]
        with pytest.raises(psycopg.errors.Error):
            # org session cannot create a public (org_id NULL) page of a private document
            c.execute(
                "INSERT INTO pages(org_id,document_id,page_no,text_source,parser,status,created_by,updated_by) "
                "VALUES (NULL,%s,1,'text_layer','pymupdf','ok','t','t')",
                (did,),
            )
