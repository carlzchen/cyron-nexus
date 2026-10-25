"""Planner-owned: migrations apply via the shared pg fixture and RLS isolates orgs for the app role."""

import uuid

import psycopg
import pytest


@pytest.mark.integration
def test_rls_isolation(pg_urls: dict[str, str]) -> None:
    owner = pg_urls["owner"].replace("postgresql+psycopg://", "postgresql://")
    app = pg_urls["app"].replace("postgresql+psycopg://", "postgresql://")
    a, b = uuid.uuid4(), uuid.uuid4()
    with psycopg.connect(owner, autocommit=True) as c:
        for o in (a, b):
            c.execute(
                "INSERT INTO orgs(id,code,name,kind,created_by,updated_by) VALUES (%s,%s,'n','broker','t','t')",
                (o, f"o-{o.hex[:8]}"),
            )
            c.execute(
                "INSERT INTO project_groups(org_id,code,name,created_by,updated_by) VALUES (%s,'g','g','t','t')",
                (o,),
            )
    with psycopg.connect(app) as c:
        c.execute("SELECT set_config('app.org_id', %s, true)", (str(a),))
        rows = c.execute("SELECT org_id FROM project_groups").fetchall()
        assert {r[0] for r in rows} == {a}
