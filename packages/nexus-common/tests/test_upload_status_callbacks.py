"""Workers refresh private upload status after terminal parse/extract events."""

import uuid

import pytest

from nexus_common import celery_app, upload_status


@pytest.mark.parametrize("name", ["parse.parse_document", "extract.extract_private_document"])
def test_worker_completion_refreshes_upload_state(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    calls: list[tuple[uuid.UUID, uuid.UUID]] = []
    monkeypatch.setattr(upload_status, "refresh_upload_status", lambda org, doc: calls.append((org, doc)))
    task = celery_app.NexusTask()
    task.name = name
    org, doc = uuid.uuid4(), uuid.uuid4()
    task.on_success({}, "task-id", (), {"org_id": str(org), "document_id": str(doc)})
    assert calls == [(org, doc)]


def test_unrelated_worker_does_not_refresh_upload(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(upload_status, "refresh_upload_status", lambda *args: pytest.fail("unrelated task"))
    task = celery_app.NexusTask()
    task.name = "agent.run_project"
    task.on_success({}, "task-id", (), {})
