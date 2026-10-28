"""An empty UBO projection cannot prove that ownership data is complete."""

from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from nexus_common.auth import Principal
from nexus_gateway.app import create_app
from nexus_gateway.deps import gateway_principal
from nexus_gateway.routers import kyb


@pytest.mark.parametrize(
    ("rows", "incomplete"), [([], True), ([False], False), ([True], True), ([False, True], True)]
)
def test_ubo_completeness(monkeypatch: pytest.MonkeyPatch, rows: list[bool], incomplete: bool) -> None:
    org, project_id, user = uuid4(), uuid4(), uuid4()
    principal = Principal(
        user_id=user,
        org_id=org,
        org_code="test",
        roles=frozenset({"analyst"}),
        group_codes=frozenset(),
        actor=f"user:{user}",
    )
    app = create_app()
    app.dependency_overrides[gateway_principal] = lambda: principal
    monkeypatch.setattr(kyb, "load_project_checked", lambda *args: SimpleNamespace(id=project_id))
    monkeypatch.setattr(kyb, "session_scope", lambda *args: nullcontext(None))
    monkeypatch.setattr(kyb, "latest_project_run", lambda *args: None)
    monkeypatch.setattr(kyb, "private_evidence_newer", lambda *args: False)
    monkeypatch.setattr(kyb, "private_documents_ready", lambda *args: True)
    now = datetime.now(UTC)
    run = SimpleNamespace(
        id=uuid4(),
        status="succeeded",
        ubo_incomplete=not rows or any(rows),
        ubo_cycles_truncated=False,
        finished_at=now,
        created_at=now,
    )
    monkeypatch.setattr(kyb, "_latest_ubo_run", lambda *args: run)
    stored = [
        SimpleNamespace(
            id=uuid4(),
            entity_id=uuid4(),
            person_entity_id=uuid4(),
            person_name="owner",
            ratio="0.3",
            control_type="equity_25",
            path=[],
            incomplete=flag,
            missing_note=None,
            updated_at=now,
        )
        for flag in rows
    ]
    monkeypatch.setattr(kyb, "_load_ubo", lambda *args: stored)
    response = TestClient(app).get(
        f"/api/v1/kyb/projects/{project_id}/ubo", params={"entity_id": str(uuid4())}
    )
    assert response.status_code == 200
    assert response.json()["incomplete"] is incomplete
    assert len(response.json()["items"]) == len(rows)
    assert response.json()["computed_at"] is not None


@pytest.mark.parametrize("status", ["running", "failed"])
def test_ubo_failed_or_running_does_not_expose_stale_rows(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    org, project_id, user, entity_id = uuid4(), uuid4(), uuid4(), uuid4()
    principal = Principal(
        user_id=user,
        org_id=org,
        org_code="test",
        roles=frozenset({"analyst"}),
        group_codes=frozenset(),
        actor=f"user:{user}",
    )
    app = create_app()
    app.dependency_overrides[gateway_principal] = lambda: principal
    monkeypatch.setattr(
        kyb, "load_project_checked", lambda *args: SimpleNamespace(id=project_id, issuer_entity_id=entity_id)
    )
    monkeypatch.setattr(kyb, "session_scope", lambda *args: nullcontext(None))
    monkeypatch.setattr(kyb, "latest_project_run", lambda *args: None)
    monkeypatch.setattr(kyb, "private_evidence_newer", lambda *args: False)
    monkeypatch.setattr(kyb, "private_documents_ready", lambda *args: True)
    monkeypatch.setattr(
        kyb, "_latest_ubo_run", lambda *args: SimpleNamespace(status=status, ubo_incomplete=None)
    )
    monkeypatch.setattr(kyb, "_load_ubo", lambda *args: pytest.fail("stale owner rows must not be read"))
    response = TestClient(app).get(f"/api/v1/kyb/projects/{project_id}/ubo")
    assert response.status_code == 200
    assert response.json()["items"] == []
    assert response.json()["incomplete"] is True
    assert response.json()["computed_at"] is None


def test_new_pipeline_hides_previously_successful_owners(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import timedelta

    org, project_id, user, entity_id = uuid4(), uuid4(), uuid4(), uuid4()
    principal = Principal(
        user_id=user,
        org_id=org,
        org_code="test",
        roles=frozenset({"analyst"}),
        group_codes=frozenset(),
        actor=f"user:{user}",
    )
    app = create_app()
    app.dependency_overrides[gateway_principal] = lambda: principal
    monkeypatch.setattr(
        kyb, "load_project_checked", lambda *args: SimpleNamespace(id=project_id, issuer_entity_id=entity_id)
    )
    monkeypatch.setattr(kyb, "session_scope", lambda *args: nullcontext(None))
    now = datetime.now(UTC)
    monkeypatch.setattr(
        kyb,
        "_latest_ubo_run",
        lambda *args: SimpleNamespace(
            status="succeeded", ubo_incomplete=False, created_at=now - timedelta(minutes=1)
        ),
    )
    monkeypatch.setattr(
        kyb, "latest_project_run", lambda *args: SimpleNamespace(status="running", started_at=now)
    )
    monkeypatch.setattr(kyb, "_load_ubo", lambda *args: pytest.fail("stale results must not be exposed"))
    response = TestClient(app).get(f"/api/v1/kyb/projects/{project_id}/ubo")
    assert response.status_code == 200
    assert response.json()["items"] == []
    assert response.json()["incomplete"] is True


def test_pending_private_review_blocks_ubo_recompute(monkeypatch: pytest.MonkeyPatch) -> None:
    from nexus_common.errors import NexusError
    from nexus_common.ubo_status import PENDING_PRIVATE_REVIEW

    project_id, org, user = uuid4(), uuid4(), uuid4()
    principal = Principal(
        user_id=user,
        org_id=org,
        org_code="test",
        roles=frozenset({"analyst"}),
        group_codes=frozenset(),
        actor=f"user:{user}",
    )
    project = SimpleNamespace(id=project_id, status_reason=PENDING_PRIVATE_REVIEW)
    monkeypatch.setattr(kyb, "load_project_checked", lambda *args: project)
    monkeypatch.setattr(kyb, "authorize_project", lambda *args, **kwargs: None)
    monkeypatch.setattr(kyb, "call_internal", lambda *args, **kwargs: pytest.fail("must not recompute"))
    with pytest.raises(NexusError) as exc:
        kyb.compute_ubo(project_id, principal)
    assert exc.value.code == "INVALID_PROJECT_STATE"
