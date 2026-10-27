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
    now = datetime.now(UTC)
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
    if not rows:
        assert response.json()["computed_at"] is None
