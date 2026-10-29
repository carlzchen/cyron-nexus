"""KYB bank updates queue a refresh without depending on the agent HTTP endpoint."""

import uuid
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

import pytest

from nexus_common.celery_app import app
from nexus_vault.service import uploads


def test_kyb_bank_refresh_dispatches_to_agent_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    org, project = uuid.uuid4(), uuid.uuid4()
    row = SimpleNamespace(is_deleted=0, scenario="kyb", current_run_no=7)
    monkeypatch.setattr(
        uploads, "session_scope", lambda *args: nullcontext(SimpleNamespace(get=lambda *args: row))
    )
    sent: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(app, "send_task", lambda name, **kwargs: sent.append((name, kwargs)))
    assert uploads.request_rules_rerun(org_id=org, project_id=project)
    assert len(sent) == 1
    name, options = sent[0]
    assert name == "agent.refresh_private_kyb"
    assert options["queue"] == "agent_control"
    assert options["kwargs"]["project_id"] == str(project)
    assert options["kwargs"]["run_no"] == 7
    uuid.UUID(options["kwargs"]["refresh_id"])


def test_kyb_bank_refresh_dispatch_failure_does_not_fail_import(monkeypatch: pytest.MonkeyPatch) -> None:
    row = SimpleNamespace(is_deleted=0, scenario="kyb", current_run_no=1)
    monkeypatch.setattr(
        uploads, "session_scope", lambda *args: nullcontext(SimpleNamespace(get=lambda *args: row))
    )

    def unavailable(*args: Any, **kwargs: Any) -> None:
        raise ConnectionError("broker unavailable")

    monkeypatch.setattr(app, "send_task", unavailable)
    assert not uploads.request_rules_rerun(org_id=uuid.uuid4(), project_id=uuid.uuid4())
