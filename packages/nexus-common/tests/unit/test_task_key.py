"""Unit tests for nexus_common.tasks: task_key formatting and run_step(s) dispatch (T06)."""

from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from nexus_common import tasks as tasks_module
from nexus_common.tasks import run_step, run_steps, task_key

CONTRACT = Path(__file__).resolve().parents[4] / "contracts" / "tasks.yaml"


class _Celery:
    """Records dispatched tasks and feeds canned AsyncResult outcomes back to run_step(s)."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.gets: list[tuple[str, int | None, bool | None]] = []
        self.outcomes: dict[str, Any] = {}

    def send_task(self, name: str, kwargs: dict[str, Any] | None = None, queue: str | None = None) -> Any:
        celery_id = f"celery-{len(self.sent)}"
        self.sent.append({"name": name, "kwargs": kwargs, "queue": queue, "id": celery_id})
        return SimpleNamespace(id=celery_id)

    def result(self, celery_id: str) -> Any:
        outcomes = self.outcomes
        gets = self.gets

        class FakeAsyncResult:
            def __init__(self, result_id: str) -> None:
                self.result_id = result_id

            def get(self, timeout: int | None = None, disable_sync_subtasks: bool | None = None) -> Any:
                gets.append((self.result_id, timeout, disable_sync_subtasks))
                outcome = outcomes[self.result_id]
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome

        return FakeAsyncResult(celery_id)


@pytest.fixture
def celery(monkeypatch: pytest.MonkeyPatch) -> _Celery:
    fake = _Celery()
    monkeypatch.setattr(tasks_module.app, "send_task", fake.send_task)
    monkeypatch.setattr(tasks_module, "AsyncResult", fake.result)
    return fake


def test_task_key_formats_contract_template() -> None:
    project_id = uuid.uuid4()
    rendered = task_key(
        "{project_id}:ingest:run{run_no}:v{version}",
        project_id=project_id,
        run_no=2,
        version=1,
    )
    assert rendered == f"{project_id}:ingest:run2:v1"


def test_task_key_formats_every_template_in_the_contract() -> None:
    tasks = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))["tasks"]
    project_id = uuid.uuid4()
    values = {
        "project_id": project_id,
        "run_no": 1,
        "document_id": uuid.uuid4(),
        "facts_digest": "a" * 16,
        "entities_digest": "b" * 16,
        "inputs_digest": "c" * 16,
        "resume_seq": 1,
        "refresh_id": uuid.uuid4(),
    }

    assert tasks, "contracts/tasks.yaml must declare tasks"
    for name, spec in tasks.items():
        rendered = task_key(spec["task_key"], version=spec["version"], **values)
        assert rendered.startswith(f"{project_id}:"), name
        assert "{" not in rendered, name
        assert "}" not in rendered, name


def test_edge_missing_template_variable_raises_key_error() -> None:
    with pytest.raises(KeyError, match="document_id"):
        task_key("{project_id}:parse:{document_id}:v1", project_id=uuid.uuid4())


def test_run_step_dispatches_on_the_contract_queue_and_waits(celery: _Celery) -> None:
    celery.outcomes["celery-0"] = {"document_id": "doc-1", "parse_status": "parsed"}

    result = run_step("parse.parse_document", {"document_id": "doc-1"}, timeout_s=42)

    assert result == {"document_id": "doc-1", "parse_status": "parsed"}
    assert celery.sent == [
        {
            "name": "parse.parse_document",
            "kwargs": {"document_id": "doc-1"},
            "queue": "parse",
            "id": "celery-0",
        }
    ]
    # disable_sync_subtasks=False is required by architecture.md 4.9 (agent nodes are sync).
    assert celery.gets == [("celery-0", 42, False)]


def test_run_step_reraises_the_remote_exception(celery: _Celery) -> None:
    celery.outcomes["celery-0"] = ValueError("remote boom")

    with pytest.raises(ValueError, match="remote boom"):
        run_step("ingest.collect_project", {"project_id": "p"}, timeout_s=5)


def test_run_step_unknown_task_name_raises_key_error(celery: _Celery) -> None:
    with pytest.raises(KeyError, match="not_a_task"):
        run_step("nope.not_a_task", {}, timeout_s=5)
    assert celery.sent == []


def test_run_steps_fans_out_and_returns_results_in_input_order(celery: _Celery) -> None:
    celery.outcomes["celery-0"] = {"document_id": "a"}
    celery.outcomes["celery-1"] = {"document_id": "b"}

    results = run_steps(
        "parse.parse_document",
        [{"document_id": "a"}, {"document_id": "b"}],
        timeout_s=30,
    )

    assert results == [{"document_id": "a"}, {"document_id": "b"}]
    assert [item["kwargs"] for item in celery.sent] == [{"document_id": "a"}, {"document_id": "b"}]
    assert {item["queue"] for item in celery.sent} == {"parse"}


def test_run_steps_waits_for_every_sibling_before_raising_the_first_failure(
    celery: _Celery,
) -> None:
    celery.outcomes["celery-0"] = RuntimeError("first failed")
    celery.outcomes["celery-1"] = {"document_id": "b"}

    with pytest.raises(RuntimeError, match="first failed"):
        run_steps(
            "parse.parse_document",
            [{"document_id": "a"}, {"document_id": "b"}],
            timeout_s=30,
        )

    # Both tasks were dispatched and both results were awaited, despite the first one failing.
    assert len(celery.sent) == 2
    assert [item[0] for item in celery.gets] == ["celery-0", "celery-1"]
