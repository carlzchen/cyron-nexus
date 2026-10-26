"""T97 / F5: projects with private material also run the ``cn_private`` ruleset.

Acceptance:

* AC1 - rerun-rules on a cn_ipo project with a private (uploaded) document runs ``cn_ipo`` and then
  ``cn_private``; both rule_runs end ``succeeded``;
* AC2 - a project without private material runs only the scenario ruleset (a public document does
  not trigger ``cn_private``);
* edge case - a failing ``cn_private`` run does not change the ``cn_ipo`` result.

The rules HTTP call is replaced with a fake that persists ``rule_runs`` the way the rules service
does; everything else (RLS, documents/project_documents, project status transitions) is real Postgres.
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Literal

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import select

from nexus_agent import graph_flow
from nexus_agent.service import runs as runs_service
from nexus_common.auth import PRINCIPAL_HEADER, SERVICE_TOKEN_HEADER, Principal, encode_principal_header
from nexus_common.config import get_settings
from nexus_common.context import task_context
from nexus_common.db import Repository, session_scope
from nexus_common.errors import NexusError
from nexus_common.models import Document, ProjectDocument, RuleRun, RuleSet
from nexus_contracts.generated.internal import Counts, GraphBackend, RuleRunResult

pytestmark = pytest.mark.integration

SERVICE_TOKEN = "t20-agent-integration-service-token"


# --------------------------------------------------------------------------- fixtures / helpers


class _DocumentRepo(Repository[Document]):
    model = Document


class _ProjectDocumentRepo(Repository[ProjectDocument]):
    model = ProjectDocument


class _RuleRunRepo(Repository[RuleRun]):
    model = RuleRun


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


def _url(project_id: uuid.UUID, suffix: str = "rerun-rules") -> str:
    return f"/internal/agent/projects/{project_id}/{suffix}"


def _upload(org_id: uuid.UUID, project_id: uuid.UUID, *, doc_type: str = "bank_statement") -> uuid.UUID:
    """Create a private (org-owned) document and link it to the project."""
    with task_context(org_id, "svc:test"), session_scope(org_id) as session:
        document = _DocumentRepo(session).add(
            org_id=org_id,
            source="upload",
            doc_type=doc_type,
            title="私有银行流水",
            object_key=f"private-{org_id}/uploads/{uuid.uuid4().hex}.csv",
            sha256=uuid.uuid4().hex * 2,
            mime_type="text/csv",
        )
        document_id = document.id
    with task_context(org_id, "svc:test"), session_scope(org_id) as session:
        _ProjectDocumentRepo(session).add(
            org_id=org_id,
            project_id=project_id,
            document_id=document_id,
        )
    return document_id


def _result(rule_run_id: uuid.UUID, status: Literal["succeeded", "failed"] = "succeeded") -> RuleRunResult:
    return RuleRunResult(
        rule_run_id=rule_run_id,
        status=status,
        backend=GraphBackend.model_validate("neo4j"),
        degraded_level=0,
        counts=Counts(hit=0, data_insufficient=0, created=0, updated=0, retired=0),
        coverage=[],
    )


class FakeRules:
    """Records the calls and writes one ``rule_runs`` row per successful invocation."""

    def __init__(
        self,
        org_id: uuid.UUID,
        project_id: uuid.UUID,
        *,
        fail: frozenset[str] = frozenset(),
        failed_status: frozenset[str] = frozenset(),
    ) -> None:
        self.org_id = org_id
        self.project_id = project_id
        self.fail = fail
        self.failed_status = failed_status
        self.calls: list[str] = []
        self.results: dict[str, uuid.UUID] = {}

    def __call__(self, principal: Any, called_project_id: uuid.UUID, code: str) -> RuleRunResult:
        del principal
        assert called_project_id == self.project_id
        self.calls.append(code)
        if code in self.fail:
            raise NexusError("INTERNAL_ERROR", f"rules service returned 500 for {code}")
        status: Literal["succeeded", "failed"] = "failed" if code in self.failed_status else "succeeded"
        with task_context(self.org_id, "svc:test"), session_scope(self.org_id) as session:
            rule_set = session.execute(
                select(RuleSet).where(RuleSet.code == code, RuleSet.is_active.is_(True))
            ).scalar_one()
            run = _RuleRunRepo(session).add(
                org_id=self.org_id,
                project_id=self.project_id,
                rule_set_id=rule_set.id,
                status=status,
                graph_backend="neo4j",
                coverage=[],
            )
            rule_run_id = run.id
        self.results[code] = rule_run_id
        return _result(rule_run_id, status)


def _rule_run_states(org_id: uuid.UUID, project_id: uuid.UUID) -> dict[str, str]:
    with session_scope(org_id) as session:
        rows = session.execute(
            select(RuleSet.code, RuleRun.status)
            .join(RuleSet, RuleSet.id == RuleRun.rule_set_id)
            .where(RuleRun.project_id == project_id, RuleRun.is_deleted == 0)
        ).all()
    return {code: status for code, status in rows}


def _reviewing_project(seed: Any) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    org_id = seed.org()
    user_id = seed.user(org_id)
    project_id = seed.project(org_id, status="reviewing", current_run_no=1, scenario="cn_ipo")
    seed.run(org_id, project_id, status="interrupted")
    return org_id, user_id, project_id


# --------------------------------------------------------------------------- AC1


def test_rerun_rules_with_private_upload_runs_cn_ipo_then_cn_private(
    seed: Any, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC1: cn_ipo first, then cn_private; both rule_runs succeeded; contract returns one run."""
    org_id, user_id, project_id = _reviewing_project(seed)
    _upload(org_id, project_id)
    fake = FakeRules(org_id, project_id)
    monkeypatch.setattr(runs_service, "_call_rules", fake)

    response = client.post(_url(project_id), headers=_headers(org_id, user_id=user_id))

    assert response.status_code == 200
    body = response.json()
    assert fake.calls == ["cn_ipo", "cn_private"]
    assert _rule_run_states(org_id, project_id) == {"cn_ipo": "succeeded", "cn_private": "succeeded"}
    # The contract exposes a single RuleRunResult, so the scenario run is the response.
    assert body["status"] == "succeeded"
    assert body["rule_run_id"] == str(fake.results["cn_ipo"])
    assert seed.project_row(org_id, project_id).status == "reviewing"


# --------------------------------------------------------------------------- AC2


def test_rerun_rules_without_private_material_runs_only_the_scenario(
    seed: Any, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC2: a public (exchange) document is not private material -> only cn_ipo runs."""
    org_id, user_id, project_id = _reviewing_project(seed)
    seed.document(org_id, project_id)  # public: documents.org_id IS NULL
    fake = FakeRules(org_id, project_id)
    monkeypatch.setattr(runs_service, "_call_rules", fake)

    response = client.post(_url(project_id), headers=_headers(org_id, user_id=user_id))

    assert response.status_code == 200
    assert fake.calls == ["cn_ipo"]
    assert _rule_run_states(org_id, project_id) == {"cn_ipo": "succeeded"}
    assert response.json()["rule_run_id"] == str(fake.results["cn_ipo"])


def test_rerun_rules_without_any_document_runs_only_the_scenario(
    seed: Any, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC2 (no documents at all): still only the scenario ruleset."""
    org_id, user_id, project_id = _reviewing_project(seed)
    fake = FakeRules(org_id, project_id)
    monkeypatch.setattr(runs_service, "_call_rules", fake)

    response = client.post(_url(project_id), headers=_headers(org_id, user_id=user_id))

    assert response.status_code == 200
    assert fake.calls == ["cn_ipo"]


# --------------------------------------------------------------------------- edge case


def test_cn_private_exception_does_not_change_the_cn_ipo_result(
    seed: Any, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Edge case: cn_private raising keeps the cn_ipo response and restores reviewing."""
    org_id, user_id, project_id = _reviewing_project(seed)
    _upload(org_id, project_id)
    fake = FakeRules(org_id, project_id, fail=frozenset({"cn_private"}))
    monkeypatch.setattr(runs_service, "_call_rules", fake)

    response = client.post(_url(project_id), headers=_headers(org_id, user_id=user_id))

    assert response.status_code == 200
    assert fake.calls == ["cn_ipo", "cn_private"]
    assert response.json()["status"] == "succeeded"
    assert response.json()["rule_run_id"] == str(fake.results["cn_ipo"])
    assert _rule_run_states(org_id, project_id) == {"cn_ipo": "succeeded"}
    assert seed.project_row(org_id, project_id).status == "reviewing"


def test_cn_private_failed_status_does_not_change_the_cn_ipo_result(
    seed: Any, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Edge case: cn_private reporting status=failed also leaves the cn_ipo result untouched."""
    org_id, user_id, project_id = _reviewing_project(seed)
    _upload(org_id, project_id)
    fake = FakeRules(org_id, project_id, failed_status=frozenset({"cn_private"}))
    monkeypatch.setattr(runs_service, "_call_rules", fake)

    response = client.post(_url(project_id), headers=_headers(org_id, user_id=user_id))

    assert response.status_code == 200
    assert response.json()["status"] == "succeeded"
    assert response.json()["rule_run_id"] == str(fake.results["cn_ipo"])
    assert _rule_run_states(org_id, project_id) == {"cn_ipo": "succeeded", "cn_private": "failed"}


# --------------------------------------------------------------------------- rules node


def _install_rules_http(
    calls: list[str],
    *,
    fail: frozenset[str] = frozenset(),
    failed_status: frozenset[str] = frozenset(),
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        code = json.loads(request.content)["rule_set_code"]
        calls.append(code)
        if code in fail:
            return httpx.Response(500, json={"code": "INTERNAL_ERROR"})
        status: Literal["succeeded", "failed"] = "failed" if code in failed_status else "succeeded"
        return httpx.Response(200, json=_result(uuid.uuid4(), status).model_dump(mode="json"))

    respx.post(f"{get_settings().rules_url}/internal/rules/runs").mock(side_effect=handler)


def _state(org_id: uuid.UUID, project_id: uuid.UUID) -> graph_flow.AgentState:
    return {
        "project_id": str(project_id),
        "org_id": str(org_id),
        "run_no": 1,
        "actor": "svc:test",
        "trace_id": "t97",
    }


@respx.mock
def test_rules_node_runs_cn_private_after_the_scenario_ruleset(seed: Any) -> None:
    """The graph ``rules`` node follows the same rule: private material -> cn_private after cn_ipo."""
    org_id = seed.org()
    project_id = seed.project(org_id, status="ruling", current_run_no=1, scenario="cn_ipo")
    seed.run(org_id, project_id)
    _upload(org_id, project_id)
    calls: list[str] = []
    _install_rules_http(calls)

    result = graph_flow.run_rules_step(_state(org_id, project_id))

    assert calls == ["cn_ipo", "cn_private"]
    assert result["status"] == "succeeded"


@respx.mock
def test_rules_node_without_private_material_runs_only_the_scenario(seed: Any) -> None:
    """The graph ``rules`` node skips cn_private when the project has no private material."""
    org_id = seed.org()
    project_id = seed.project(org_id, status="ruling", current_run_no=1, scenario="cn_ipo")
    seed.run(org_id, project_id)
    seed.document(org_id, project_id)
    calls: list[str] = []
    _install_rules_http(calls)

    graph_flow.run_rules_step(_state(org_id, project_id))

    assert calls == ["cn_ipo"]


@respx.mock
def test_rules_node_survives_a_failing_cn_private(seed: Any) -> None:
    """Edge case at the graph node: a dead cn_private call still returns the cn_ipo payload."""
    org_id = seed.org()
    project_id = seed.project(org_id, status="ruling", current_run_no=1, scenario="cn_ipo")
    seed.run(org_id, project_id)
    _upload(org_id, project_id)
    calls: list[str] = []
    _install_rules_http(calls, fail=frozenset({"cn_private"}))

    result = graph_flow.run_rules_step(_state(org_id, project_id))

    assert calls == ["cn_ipo", "cn_private"]
    assert result["status"] == "succeeded"
