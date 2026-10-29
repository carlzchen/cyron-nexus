"""Private KYB refresh runs graph dependencies before rule and UBO calculations."""

import uuid
from typing import Any

import pytest

from nexus_agent.service import runs
from nexus_common.auth import Principal
from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_common.models import Project
from nexus_common.ubo_status import PENDING_PRIVATE_REVIEW
from nexus_contracts.generated.internal import Counts, GraphBackend, RuleRunResult

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("failing_step", [None, "graph.build_project", "cn_private"])
def test_refresh_orders_steps_and_retains_review_marker(
    seed: Any, monkeypatch: pytest.MonkeyPatch, failing_step: str | None
) -> None:
    org = seed.org()
    project = seed.project(org, scenario="kyb", status="reviewing", current_run_no=1)
    with session_scope(org) as session:
        row = session.get(Project, project)
        assert row is not None
        row.status_reason = PENDING_PRIVATE_REVIEW
    calls: list[str] = []
    monkeypatch.setattr(runs, "private_documents_ready", lambda *args: True)

    def step(name: str, kwargs: Any, timeout: int) -> dict[str, Any]:
        calls.append(name)
        if name == failing_step:
            raise NexusError("INTERNAL_ERROR", "failure")
        return {}

    result = RuleRunResult(
        rule_run_id=uuid.uuid4(),
        status="succeeded",
        backend=GraphBackend.model_validate("neo4j"),
        degraded_level=0,
        counts=Counts(hit=0, data_insufficient=0, created=0, updated=0, retired=0),
        coverage=[],
    )

    def rules(principal: Any, project_id: Any, code: str) -> RuleRunResult:
        calls.append(code)
        if code == failing_step:
            raise NexusError("INTERNAL_ERROR", "failure")
        return result

    monkeypatch.setattr(runs, "run_step", step)
    monkeypatch.setattr(runs, "_call_rules", rules)
    monkeypatch.setattr(runs, "_call_kyb_ubo", lambda *args: calls.append("ubo"))
    principal = Principal(user_id=None, org_id=org, org_code="", actor="svc:test")
    if failing_step:
        with pytest.raises(NexusError):
            runs.refresh_private_kyb(principal, project, 1, "trace")
    else:
        assert runs.refresh_private_kyb(principal, project, 1, "trace") == {"status": "refreshed"}
        assert calls == ["extract.resolve_project", "graph.build_project", "kyb_ubo", "ubo", "cn_private"]
    if failing_step == "graph.build_project":
        assert calls == ["extract.resolve_project", "graph.build_project"]
    with session_scope(org) as session:
        row = session.get(Project, project)
        assert row is not None
        assert row.status == "reviewing"
        assert row.status_reason == PENDING_PRIVATE_REVIEW


@pytest.mark.parametrize("waiting_on", ["project", "documents"])
def test_refresh_waits_for_project_and_documents(
    seed: Any, monkeypatch: pytest.MonkeyPatch, waiting_on: str
) -> None:
    from nexus_common.errors import TransientError

    org = seed.org()
    status = "created" if waiting_on == "project" else "reviewing"
    project = seed.project(org, scenario="kyb", status=status)
    monkeypatch.setattr(runs, "private_documents_ready", lambda *args: False)
    monkeypatch.setattr(runs, "run_step", lambda *args: pytest.fail("must wait before starting steps"))
    principal = Principal(user_id=None, org_id=org, org_code="", actor="svc:test")
    with pytest.raises(TransientError):
        runs.refresh_private_kyb(principal, project, 1, "trace")
    with session_scope(org) as session:
        row = session.get(Project, project)
        assert row is not None
        assert row.status == status
