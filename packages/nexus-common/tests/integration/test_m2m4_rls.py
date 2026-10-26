"""T31 / AC4: 0002 row level security for the strict org tables (export_items, ocr_runs, ubo_results)."""

from __future__ import annotations

import uuid

import psycopg
import pytest

pytestmark = pytest.mark.integration

STRICT_TABLES = ("export_items", "ocr_runs", "ubo_results")


def _dsn(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


def _org(conn: psycopg.Connection, org: uuid.UUID | None) -> None:
    conn.execute("SELECT set_config('app.org_id', %s, true)", (str(org) if org else "",))


@pytest.fixture
def two_orgs(pg_urls: dict[str, str]) -> tuple[uuid.UUID, uuid.UUID]:
    a, b = uuid.uuid4(), uuid.uuid4()
    with psycopg.connect(_dsn(pg_urls["owner"]), autocommit=True) as conn:
        for org in (a, b):
            conn.execute(
                "INSERT INTO orgs(id,code,name,kind,created_by,updated_by) "
                "VALUES (%s,%s,'n','broker','t','t')",
                (org, f"o-{org.hex[:8]}"),
            )
    return a, b


def _seed_org(pg_urls: dict[str, str], org: uuid.UUID) -> None:
    """Create one export_item, one ocr_run and one ubo_result owned by ``org`` (app role, RLS on)."""
    sha = uuid.uuid4().hex + uuid.uuid4().hex
    with psycopg.connect(_dsn(pg_urls["app"])) as conn:
        _org(conn, org)
        group_id = conn.execute(
            "INSERT INTO project_groups(org_id,code,name,created_by,updated_by) "
            "VALUES (%s,'g','g','t','t') RETURNING id",
            (org,),
        ).fetchone()[0]
        project_id = conn.execute(
            "INSERT INTO projects(org_id,group_id,scenario,issuer_key,title,exchange,created_by,updated_by) "
            "VALUES (%s,%s,'cn_ipo','issuer','t','sse','t','t') RETURNING id",
            (org, group_id),
        ).fetchone()[0]
        template_id = conn.execute(
            "INSERT INTO dd_templates(org_id,code,kind,name,version,docx_object_key,mapping_yaml,"
            "created_by,updated_by) VALUES (%s,'tpl','custom','tpl',1,'k','m','t','t') RETURNING id",
            (org,),
        ).fetchone()[0]
        export_id = conn.execute(
            "INSERT INTO exports(org_id,project_id,template_id,created_by,updated_by) "
            "VALUES (%s,%s,%s,'t','t') RETURNING id",
            (org, project_id, template_id),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO export_items(org_id,export_id,code,title,status,reason,created_by,updated_by) "
            "VALUES (%s,%s,'5-12-1','t','manual_required','missing','t','t')",
            (org, export_id),
        )
        document_id = conn.execute(
            "INSERT INTO documents(org_id,source,doc_type,title,object_key,sha256,mime_type,"
            "created_by,updated_by) VALUES (%s,'upload','contract','c','k',%s,'application/pdf','t','t') "
            "RETURNING id",
            (org, sha),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO ocr_runs(org_id,document_id,page_no,engine,status,error,created_by,updated_by) "
            "VALUES (%s,%s,1,'mineru','failed','boom','t','t')",
            (org, document_id),
        )
        entity_id = conn.execute(
            "INSERT INTO entities(org_id,kind,name,created_by,updated_by) "
            "VALUES (%s,'company','Issuer','t','t') RETURNING id",
            (org,),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO ubo_results(org_id,project_id,entity_id,person_name,ratio,control_type,"
            "created_by,updated_by) VALUES (%s,%s,%s,'Boss','0.5','senior_management_fallback','t','t')",
            (org, project_id, entity_id),
        )


def test_strict_tables_isolate_orgs(pg_urls: dict[str, str], two_orgs: tuple[uuid.UUID, uuid.UUID]) -> None:
    a, b = two_orgs
    _seed_org(pg_urls, a)
    _seed_org(pg_urls, b)

    with psycopg.connect(_dsn(pg_urls["app"])) as conn:
        _org(conn, a)
        for table in STRICT_TABLES:
            rows = conn.execute(f"SELECT org_id FROM {table}").fetchall()
            assert {row[0] for row in rows} == {a}, table


def test_platform_session_sees_no_strict_rows(
    pg_urls: dict[str, str], two_orgs: tuple[uuid.UUID, uuid.UUID]
) -> None:
    a, _ = two_orgs
    _seed_org(pg_urls, a)

    with psycopg.connect(_dsn(pg_urls["app"])) as conn:
        _org(conn, None)
        for table in STRICT_TABLES:
            count = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            assert count == 0, table


def test_org_cannot_insert_row_for_another_org(
    pg_urls: dict[str, str], two_orgs: tuple[uuid.UUID, uuid.UUID]
) -> None:
    a, b = two_orgs
    with psycopg.connect(_dsn(pg_urls["app"])) as conn:
        _org(conn, a)
        assert conn.execute("SELECT count(*) FROM project_groups WHERE org_id = %s", (b,)).fetchone() == (0,)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(
                "INSERT INTO project_groups(org_id,code,name,created_by,updated_by) "
                "VALUES (%s,'g2','g2','t','t')",
                (b,),
            )
