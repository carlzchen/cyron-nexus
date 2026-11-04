"""KYB rule refresh calls the dedicated UBO endpoint with the internal contract."""

import uuid
from contextlib import nullcontext
from typing import Any

import pytest

from nexus_agent.service import runs
from nexus_common.auth import Principal
from nexus_common.errors import NexusError


def test_kyb_ubo_request_uses_project_subject_and_persists(monkeypatch: pytest.MonkeyPatch) -> None:
    org_id, project_id, entity_id, rule_run_id = (uuid.uuid4() for _ in range(4))
    principal = Principal(user_id=None, org_id=org_id, org_code="test", actor="svc:test")
    seen: list[tuple[str, Any]] = []

    class Response:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {
                "project_id": str(project_id),
                "entity_id": str(entity_id),
                "rule_run_id": str(rule_run_id),
                "owners": [],
                "incomplete": True,
                "cycles_truncated": False,
                "degraded_level": 0,
            }

    class Http:
        def post(self, path: str, *, json: Any) -> Response:
            seen.append((path, json))
            return Response()

    monkeypatch.setattr(runs, "client", lambda name, **_kwargs: nullcontext(Http()))
    monkeypatch.setattr(runs, "outbound_principal", lambda header: nullcontext())
    result = runs._call_kyb_ubo(principal, project_id)
    assert result.rule_run_id == rule_run_id
    assert seen == [
        (
            "/internal/rules/ubo",
            {
                "project_id": str(project_id),
                "entity_id": None,
                "rule_ids": None,
                "persist": True,
            },
        )
    ]


def test_kyb_ubo_http_failure_is_not_success(monkeypatch: pytest.MonkeyPatch) -> None:
    class Http:
        def post(self, path: str, *, json: Any) -> Any:
            return type("Response", (), {"status_code": 503})()

    monkeypatch.setattr(runs, "client", lambda name, **_kwargs: nullcontext(Http()))
    monkeypatch.setattr(runs, "outbound_principal", lambda header: nullcontext())
    principal = Principal(user_id=None, org_id=uuid.uuid4(), org_code="test", actor="svc:test")
    with pytest.raises(NexusError) as error:
        runs._call_kyb_ubo(principal, uuid.uuid4())
    assert error.value.code == "INTERNAL_ERROR"
