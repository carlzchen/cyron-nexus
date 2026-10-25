"""Planner-owned (review X10): TransientError retries with backoff; final failure marks pipeline_tasks."""

import uuid

import psycopg
import pytest

from nexus_common.celery_app import app, mark_task_failed
from nexus_common.errors import NexusError, TransientError

pytestmark = pytest.mark.integration


def _dsn(u: str) -> str:
    return u.replace("postgresql+psycopg://", "postgresql://")


def _project_with_task(pg_urls: dict[str, str], celery_id: str) -> uuid.UUID:
    org, grp, proj = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    with psycopg.connect(_dsn(pg_urls["owner"]), autocommit=True) as c:
        c.execute(
            "INSERT INTO orgs(id,code,name,kind,created_by,updated_by) VALUES (%s,%s,'n','broker','t','t')",
            (org, f"o-{org.hex[:8]}"),
        )
    with psycopg.connect(_dsn(pg_urls["app"])) as c:
        c.execute("SELECT set_config('app.org_id', %s, true)", (str(org),))
        c.execute(
            "INSERT INTO project_groups(id,org_id,code,name,created_by,updated_by) VALUES (%s,%s,'g','g','t','t')",
            (grp, org),
        )
        c.execute(
            "INSERT INTO projects(id,org_id,group_id,scenario,exchange,issuer_key,title,created_by,updated_by) "
            "VALUES (%s,%s,%s,'cn_ipo','sse',%s,'t','t','t')",
            (proj, org, grp, f"sse:{proj.hex[:8]}"),
        )
        c.execute(
            "INSERT INTO pipeline_tasks(org_id,project_id,run_no,step,task_key,status,celery_id,created_by,updated_by) "
            "VALUES (%s,%s,1,'parse',%s,'running',%s,'t','t')",
            (org, proj, f"k-{celery_id}", celery_id),
        )
        c.commit()
    return org


def _row(pg_urls: dict[str, str], org: uuid.UUID, celery_id: str) -> tuple:
    with psycopg.connect(_dsn(pg_urls["app"])) as c:
        c.execute("SELECT set_config('app.org_id', %s, true)", (str(org),))
        return c.execute(
            "SELECT status, error_code FROM pipeline_tasks WHERE celery_id=%s", (celery_id,)
        ).fetchone()


def test_non_transient_failure_marks_failed(pg_urls: dict[str, str]) -> None:
    from nexus_common.db import reset_engine

    reset_engine()
    cid = uuid.uuid4().hex
    org = _project_with_task(pg_urls, cid)
    assert mark_task_failed(cid, str(org), NexusError("LLM_OUTPUT_INVALID", "x"), dead=False) == 1
    assert _row(pg_urls, org, cid) == ("failed", "llm_output_invalid")


def test_exhausted_transient_failure_marks_dead(pg_urls: dict[str, str]) -> None:
    from nexus_common.db import reset_engine

    reset_engine()
    cid = uuid.uuid4().hex
    org = _project_with_task(pg_urls, cid)
    assert mark_task_failed(cid, str(org), TransientError("503"), dead=True) == 1
    assert _row(pg_urls, org, cid) == ("dead", "upstream_unavailable")


def test_transient_error_is_retried_then_raised() -> None:
    calls = {"n": 0}

    @app.task(name="test.flaky", bind=True)
    def flaky(self, **_: object) -> str:  # type: ignore[no-untyped-def]
        calls["n"] += 1
        raise TransientError("boom")

    app.conf.task_always_eager = True
    try:
        # apply() re-runs retries eagerly only when throw=False; the final result carries the error.
        result = flaky.apply(kwargs={})
        assert result.failed()
        assert isinstance(result.result, TransientError)
    finally:
        app.conf.task_always_eager = False
    assert calls["n"] == 3  # first try + max_retries (default 2)
