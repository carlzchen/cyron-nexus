"""T20 API acceptance tests: startRun, review:complete prerequisites and rerun-rules.

The routers are exercised with the real internal-service auth headers. Celery dispatch and the
synchronous rules HTTP call are replaced; everything else (RLS, row locks, unique indexes,
project_runs, reviews) is real Postgres.
"""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from nexus_agent.app import create_app
from nexus_agent.service import runs as runs_service
from nexus_common.auth import PRINCIPAL_HEADER, SERVICE_TOKEN_HEADER, Principal, encode_principal_header
from nexus_common.db import session_scope
from nexus_common.models import Document, Project, ProjectDocument, ProjectRun
from nexus_common.ubo_status import PENDING_PRIVATE_REVIEW
from nexus_contracts.generated.internal import Counts, GraphBackend, RuleRunResult

pytestmark = pytest.mark.integration

SERVICE_TOKEN = "t20-agent-integration-service-token"


def _headers(org_id: uuid.UUID, *, user_id: uuid.UUID | None = None) -> dict[str, str]:
    principal = Principal(
        user_id=user_id,
        org_id=org_id,
        org_code="test-org",
        roles=frozenset({"reviewer"}),
        group_codes=frozenset(),
        actor=f"user:{user_id}" if user_id else "svc:test",
    )
    return {
        SERVICE_TOKEN_HEADER: SERVICE_TOKEN,
        PRINCIPAL_HEADER: encode_principal_header(principal),
    }


def _url(project_id: uuid.UUID, suffix: str) -> str:
    return f"/internal/agent/projects/{project_id}/{suffix}"


def test_concurrent_start_one_wins(seed: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """AC4: two concurrent startRun -> one 202, one 409 PIPELINE_RUNNING."""
    org_id = seed.org()
    project_id = seed.project(org_id, status="created")
    dispatched: list[int] = []

    def fake_dispatch(**kwargs: Any) -> str:
        dispatched.append(int(kwargs["run_no"]))
        return f"celery-{kwargs['run_no']}"

    monkeypatch.setattr(runs_service, "dispatch_run", fake_dispatch)
    url = _url(project_id, "runs")
    request_headers = _headers(org_id)

    def call() -> Any:
        return TestClient(create_app()).post(url, headers=request_headers)

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: call(), range(2)))

    statuses = sorted(response.status_code for response in responses)
    assert statuses == [202, 409]
    conflict = next(response for response in responses if response.status_code == 409)
    assert conflict.json()["code"] == "PIPELINE_RUNNING"
    accepted = next(response for response in responses if response.status_code == 202)
    assert accepted.json()["run_no"] == 1

    with session_scope(org_id) as session:
        active = session.execute(
            select(func.count())
            .select_from(ProjectRun)
            .where(
                ProjectRun.project_id == project_id,
                ProjectRun.status.in_(("running", "interrupted")),
                ProjectRun.is_deleted == 0,
            )
        ).scalar_one()
        total = session.execute(
            select(func.count()).select_from(ProjectRun).where(ProjectRun.project_id == project_id)
        ).scalar_one()
    assert active == 1
    assert total == 1
    assert dispatched == [1]


def test_review_complete_rejects_open_hit_flags(
    seed: Any, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC5: an open hit flag -> 409 OPEN_FLAGS_REMAIN and no resume dispatch."""
    org_id = seed.org()
    user_id = seed.user(org_id)
    project_id = seed.project(org_id, status="reviewing", current_run_no=1)
    seed.run(org_id, project_id, status="interrupted")
    seed.flag(org_id, project_id, review_status="open")
    resumed: list[dict[str, Any]] = []
    monkeypatch.setattr(runs_service, "dispatch_resume", lambda **kwargs: resumed.append(kwargs) or "x")

    response = client.post(_url(project_id, "review:complete"), headers=_headers(org_id, user_id=user_id))

    assert response.status_code == 409
    assert response.json()["code"] == "OPEN_FLAGS_REMAIN"
    assert resumed == []
    assert seed.reviews(org_id, project_id) == []


def test_review_complete_rejects_open_data_insufficient_flags(
    seed: Any, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unacknowledged data_insufficient flag also blocks review completion."""
    org_id = seed.org()
    user_id = seed.user(org_id)
    project_id = seed.project(org_id, status="reviewing", current_run_no=1)
    seed.run(org_id, project_id, status="interrupted")
    seed.flag(org_id, project_id, review_status="open", outcome="data_insufficient", rule_id="CN-02")
    resumed: list[dict[str, Any]] = []
    monkeypatch.setattr(runs_service, "dispatch_resume", lambda **kwargs: resumed.append(kwargs) or "x")

    response = client.post(_url(project_id, "review:complete"), headers=_headers(org_id, user_id=user_id))

    assert response.status_code == 409
    assert response.json()["code"] == "OPEN_FLAGS_REMAIN"
    assert resumed == []


def test_review_complete_twice_dispatches_resume_once(
    seed: Any, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A double-click must not resume the graph twice: second call is 409 INVALID_PROJECT_STATE."""
    org_id = seed.org()
    user_id = seed.user(org_id)
    project_id = seed.project(org_id, status="reviewing", current_run_no=1)
    seed.run(org_id, project_id, status="interrupted")
    resumed: list[dict[str, Any]] = []
    monkeypatch.setattr(runs_service, "dispatch_resume", lambda **kwargs: resumed.append(kwargs) or "x")

    first = client.post(_url(project_id, "review:complete"), headers=_headers(org_id, user_id=user_id))
    second = client.post(_url(project_id, "review:complete"), headers=_headers(org_id, user_id=user_id))

    assert first.status_code == 202
    assert second.status_code == 409
    assert second.json()["code"] == "INVALID_PROJECT_STATE"
    assert len(resumed) == 1
    assert len(seed.reviews(org_id, project_id)) == 1


def test_review_complete_rejects_pending_candidates(
    seed: Any, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Edge case: a pending candidate -> 409 PENDING_CANDIDATES_REMAIN."""
    org_id = seed.org()
    user_id = seed.user(org_id)
    project_id = seed.project(org_id, status="reviewing", current_run_no=1)
    seed.run(org_id, project_id, status="interrupted")
    seed.pending_candidate(org_id, project_id)
    resumed: list[dict[str, Any]] = []
    monkeypatch.setattr(runs_service, "dispatch_resume", lambda **kwargs: resumed.append(kwargs) or "x")

    response = client.post(_url(project_id, "review:complete"), headers=_headers(org_id, user_id=user_id))

    assert response.status_code == 409
    assert response.json()["code"] == "PENDING_CANDIDATES_REMAIN"
    assert resumed == []


def test_review_complete_records_review_and_resumes(
    seed: Any, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Happy path: prerequisites met -> review record + resume dispatch + 202."""
    org_id = seed.org()
    user_id = seed.user(org_id)
    project_id = seed.project(org_id, status="reviewing", current_run_no=1)
    seed.run(org_id, project_id, status="interrupted")
    resumed: list[dict[str, Any]] = []
    monkeypatch.setattr(runs_service, "dispatch_resume", lambda **kwargs: resumed.append(kwargs) or "x")

    response = client.post(_url(project_id, "review:complete"), headers=_headers(org_id, user_id=user_id))

    assert response.status_code == 202
    assert response.json()["status"] == "reviewing"
    assert response.json()["run_no"] == 1
    reviews = seed.reviews(org_id, project_id)
    assert len(reviews) == 1
    assert reviews[0].target_type == "project"
    assert reviews[0].decision == "complete_review"
    assert resumed
    assert resumed[0]["resume"] == {"action": "review_complete"}
    assert resumed[0]["resume_seq"] == 1


def test_rerun_rules_is_synchronous_and_restores_reviewing(
    seed: Any, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """reviewing -> ruling -> reviewing around the synchronous rules call."""
    org_id = seed.org()
    user_id = seed.user(org_id)
    project_id = seed.project(org_id, status="reviewing", current_run_no=1)
    seed.run(org_id, project_id, status="interrupted")
    result = RuleRunResult(
        rule_run_id=uuid.uuid4(),
        status="succeeded",
        backend=GraphBackend.model_validate("neo4j"),
        degraded_level=0,
        counts=Counts(hit=1, data_insufficient=0, created=1, updated=0, retired=0),
        coverage=[],
    )
    seen: list[tuple[uuid.UUID, str]] = []

    def fake_call(principal: Any, called_project_id: uuid.UUID, code: str) -> RuleRunResult:
        seen.append((called_project_id, code))
        assert seed.project_row(org_id, project_id).status == "ruling"
        return result

    monkeypatch.setattr(runs_service, "_call_rules", fake_call)

    response = client.post(_url(project_id, "rerun-rules"), headers=_headers(org_id, user_id=user_id))

    assert response.status_code == 200
    assert response.json()["status"] == "succeeded"
    assert seen == [(project_id, "cn_ipo")]
    assert seed.project_row(org_id, project_id).status == "reviewing"


def test_rerun_rules_rejects_when_already_running(
    seed: Any, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A project already in ruling -> 409 RULES_RERUNNING, without calling rules again."""
    org_id = seed.org()
    user_id = seed.user(org_id)
    project_id = seed.project(org_id, status="ruling", current_run_no=1)
    seed.run(org_id, project_id, status="interrupted")
    called: list[Any] = []
    monkeypatch.setattr(runs_service, "_call_rules", lambda *args: called.append(args))

    response = client.post(_url(project_id, "rerun-rules"), headers=_headers(org_id, user_id=user_id))

    assert response.status_code == 409
    assert response.json()["code"] == "RULES_RERUNNING"
    assert called == []
    assert seed.project_row(org_id, project_id).status == "ruling"


@pytest.mark.parametrize("pending_marker", [True, False])
def test_kyb_review_cannot_finish_with_unreviewed_private_evidence(
    seed: Any, client: TestClient, monkeypatch: pytest.MonkeyPatch, pending_marker: bool
) -> None:
    org_id = seed.org()
    user_id = seed.user(org_id)
    project_id = seed.project(org_id, scenario="kyb", status="reviewing", current_run_no=1)
    seed.run(org_id, project_id, status="interrupted")
    with session_scope(org_id) as session:
        project = session.get(Project, project_id)
        assert project is not None
        if pending_marker:
            project.status_reason = PENDING_PRIVATE_REVIEW
        else:
            document = Document(
                org_id=org_id,
                source="upload",
                doc_type="contract",
                title="待处理合同",
                object_key=f"uploads/{uuid.uuid4()}.pdf",
                sha256=uuid.uuid4().hex * 2,
                mime_type="application/pdf",
                parse_status="pending",
                created_by="test",
                updated_by="test",
            )
            session.add(document)
            session.flush()
            session.add(
                ProjectDocument(
                    org_id=org_id,
                    project_id=project_id,
                    document_id=document.id,
                    created_by="test",
                    updated_by="test",
                )
            )
    resumed: list[dict[str, Any]] = []
    monkeypatch.setattr(runs_service, "dispatch_resume", lambda **kwargs: resumed.append(kwargs) or "x")
    response = client.post(_url(project_id, "review:complete"), headers=_headers(org_id, user_id=user_id))
    assert response.status_code == 409
    assert response.json()["code"] == "INVALID_PROJECT_STATE"
    assert resumed == []
    assert seed.reviews(org_id, project_id) == []
    assert seed.project_row(org_id, project_id).status == "reviewing"


@pytest.mark.parametrize("ubo_fails", [False, True])
def test_kyb_rule_rerun_also_refreshes_ubo_and_restores_state(
    seed: Any, client: TestClient, monkeypatch: pytest.MonkeyPatch, ubo_fails: bool
) -> None:
    from nexus_common.errors import NexusError

    org_id = seed.org()
    project_id = seed.project(org_id, scenario="kyb", status="reviewing", current_run_no=1)
    seed.run(org_id, project_id, status="interrupted")
    result = RuleRunResult(
        rule_run_id=uuid.uuid4(),
        status="succeeded",
        backend=GraphBackend.model_validate("neo4j"),
        degraded_level=0,
        counts=Counts(hit=0, data_insufficient=0, created=0, updated=0, retired=0),
        coverage=[],
    )
    calls: list[str] = []

    def fake_rules(principal: Any, called_project_id: uuid.UUID, code: str) -> RuleRunResult:
        assert called_project_id == project_id
        calls.append(code)
        return result

    def fake_ubo(principal: Any, called_project_id: uuid.UUID) -> None:
        assert called_project_id == project_id
        calls.append("ubo")
        if ubo_fails:
            raise NexusError("INTERNAL_ERROR", "UBO failed")

    monkeypatch.setattr(runs_service, "_call_rules", fake_rules)
    monkeypatch.setattr(runs_service, "_call_kyb_ubo", fake_ubo)
    response = client.post(_url(project_id, "rerun-rules"), headers=_headers(org_id))
    assert response.status_code == (500 if ubo_fails else 200)
    assert calls == ["kyb_ubo", "ubo"]
    assert seed.project_row(org_id, project_id).status == "reviewing"
