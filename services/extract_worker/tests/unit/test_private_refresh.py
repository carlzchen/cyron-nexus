"""Private rule updates follow successful fact persistence, never dispatch."""

import uuid
from contextlib import nullcontext
from typing import Any

import pytest

from nexus_extract_worker import tasks


def test_rule_refresh_runs_after_private_extraction(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    monkeypatch.setattr(tasks, "task_context", lambda *args: nullcontext())

    def extract(**kwargs: Any) -> dict[str, Any]:
        events.append("facts_committed")
        return {"facts_total": 1}

    def refresh(*args: Any) -> bool:
        events.append("refresh_requested")
        return True

    monkeypatch.setattr(tasks.tasks_private, "extract_private_document", extract)
    monkeypatch.setattr(tasks, "request_after_extraction", refresh)
    result = tasks.extract_private_document.run(
        org_id=str(uuid.uuid4()),
        actor="svc:test",
        project_id=str(uuid.uuid4()),
        run_no=1,
        trace_id="trace",
        document_id=str(uuid.uuid4()),
        doc_type="contract",
    )
    assert result == {"facts_total": 1}
    assert events == ["facts_committed", "refresh_requested"]


def test_failed_extraction_never_requests_rule_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tasks, "task_context", lambda *args: nullcontext())

    def fail(**kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("extract failed")

    monkeypatch.setattr(tasks.tasks_private, "extract_private_document", fail)
    monkeypatch.setattr(tasks, "request_after_extraction", lambda *args: pytest.fail("must not refresh"))
    with pytest.raises(RuntimeError):
        tasks.extract_private_document.run(
            org_id=str(uuid.uuid4()),
            actor="svc:test",
            project_id=str(uuid.uuid4()),
            run_no=1,
            trace_id="trace",
            document_id=str(uuid.uuid4()),
            doc_type="contract",
        )
