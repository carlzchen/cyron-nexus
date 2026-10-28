"""Private refresh preserves incomplete status when agent is busy or unavailable."""

from typing import Any

import httpx
import pytest
import respx

from nexus_common.config import get_settings
from nexus_common.db import session_scope
from nexus_common.models import Project
from nexus_extract_worker.service.private_refresh import PENDING_NOTE, request_after_extraction

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("status_code", [200, 409, 503])
@respx.mock
def test_refresh_keeps_review_note_even_when_request_is_accepted(seed: Any, status_code: int) -> None:
    org = seed.org()
    project = seed.project(org)
    url = f"{get_settings().agent_url.rstrip('/')}/internal/agent/projects/{project}/rerun-rules"
    route = respx.post(url).mock(return_value=httpx.Response(status_code, json={}))
    accepted = request_after_extraction(org, project, "svc:test")
    assert accepted is (status_code == 200)
    assert route.called
    with session_scope(org) as session:
        row = session.get(Project, project)
        assert row is not None
        assert row.completeness == "incomplete"
        assert row.status_reason == PENDING_NOTE


@respx.mock
def test_existing_project_reason_is_preserved_without_repeating_private_note(seed: Any) -> None:
    org = seed.org()
    project = seed.project(org)
    with session_scope(org) as session:
        row = session.get(Project, project)
        assert row is not None
        row.status_reason = "原有提示"
    url = f"{get_settings().agent_url.rstrip('/')}/internal/agent/projects/{project}/rerun-rules"
    respx.post(url).mock(return_value=httpx.Response(200, json={}))
    request_after_extraction(org, project, "svc:test")
    request_after_extraction(org, project, "svc:test")
    with session_scope(org) as session:
        row = session.get(Project, project)
        assert row is not None
        assert row.status_reason is not None
        assert "原有提示" in row.status_reason
        assert row.status_reason.count(PENDING_NOTE) == 1


def test_kyb_refresh_is_dispatched_asynchronously(seed: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from nexus_common.celery_app import app

    org = seed.org()
    project = seed.project(org)
    with session_scope(org) as session:
        row = session.get(Project, project)
        assert row is not None
        row.scenario = "kyb"
        row.exchange = None
        row.board = None
        row.external_ref = None
    calls: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(app, "send_task", lambda name, **kwargs: calls.append((name, kwargs)))
    assert request_after_extraction(org, project, "svc:test")
    assert len(calls) == 1
    name, arguments = calls[0]
    assert name == "agent.refresh_private_kyb"
    assert arguments["queue"] == "agent_control"
    assert arguments["kwargs"]["project_id"] == str(project)
    with session_scope(org) as session:
        row = session.get(Project, project)
        assert row is not None
        assert row.status_reason == PENDING_NOTE
