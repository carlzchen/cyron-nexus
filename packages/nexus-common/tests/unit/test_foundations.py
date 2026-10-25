"""Planner-owned tests for the implemented foundations (config, errors, context, app factory)."""

import uuid

from fastapi import APIRouter
from fastapi.testclient import TestClient

from nexus_common.context import current, task_context
from nexus_common.errors import NexusError
from nexus_common.http import create_service_app


def test_problem_json_and_trace_id() -> None:
    r = APIRouter()

    @r.get("/boom")
    def boom() -> None:
        raise NexusError("PROJECT_EXISTS", "dup", existing_project_id="x")

    c = TestClient(create_service_app("t", routers=[(r, "")]))
    resp = c.get("/boom", headers={"X-Request-ID": "abc"})
    assert resp.status_code == 409
    assert resp.headers["content-type"].startswith("application/problem+json")
    body = resp.json()
    assert body["code"] == "PROJECT_EXISTS"
    assert body["trace_id"] == "abc"
    assert body["existing_project_id"] == "x"
    assert resp.headers["X-Request-ID"] == "abc"


def test_not_found_codes_default_404() -> None:
    assert NexusError("FLAG_NOT_FOUND").status == 404


def test_readyz_reports_failing_check() -> None:
    c = TestClient(create_service_app("t", readiness_checks={"db": lambda: False}))
    assert c.get("/readyz").status_code == 503


def test_task_context_restores() -> None:
    org = uuid.uuid4()
    with task_context(org, "svc:x", trace_id="t1"):
        assert current().org_id == org
        assert current().trace_id == "t1"
    assert current().org_id is None
