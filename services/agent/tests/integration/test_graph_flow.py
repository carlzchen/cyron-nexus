"""T20 graph-flow acceptance tests (plan.md T20, contracts/tasks.yaml#agent.run_project).

``run_step`` and the rules HTTP port are replaced with fakes; Postgres (project state,
project_runs, LangGraph checkpoints) is real.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import pytest
from langgraph.types import Command

from nexus_agent import graph_flow
from nexus_agent.graph_flow import build_graph, postgres_checkpointer
from nexus_agent.tasks import resume_project, run_project
from nexus_common.context import task_context

pytestmark = pytest.mark.integration


class Crash(BaseException):
    """Simulates a worker dying mid-node: it must not be converted into a partial project."""


def _result_for(name: str, kwargs: dict[str, Any], document_ids: list[str]) -> dict[str, Any]:
    document_id = kwargs.get("document_id")
    if name == "ingest.collect_project":
        return {"document_ids": document_ids, "missing": []}
    if name == "parse.parse_document":
        return {
            "document_id": document_id,
            "parse_status": "parsed",
            "pages": 1,
            "pages_needing_attention": 0,
            "sections": 1,
            "tables": 0,
            "chunks": 1,
            "embedded": 1,
            "degraded_level": 0,
        }
    if name == "extract.extract_document":
        return {
            "document_id": document_id,
            "facts_total": 1,
            "facts_verified": 1,
            "facts_fuzzy": 0,
            "facts_unverified": 0,
            "conflicts": 0,
            "runs": 1,
            "degraded_level": 0,
        }
    if name == "extract.resolve_project":
        return {
            "entities_created": 1,
            "entities_matched": 0,
            "aliases_created": 0,
            "candidates_created": 0,
            "facts_linked": 1,
        }
    if name == "registry.enrich_project":
        return {"candidates": 0, "looked_up": 0, "facts_written": 0, "skipped": {}, "degraded_level": 0}
    if name == "graph.build_project":
        return {
            "nodes_upserted": 1,
            "edges_upserted": 0,
            "edges_retired": 0,
            "neo4j_written": True,
            "pg_written": True,
            "degraded_level": 0,
        }
    return {"degraded_level": 0}


class FakeSteps:
    def __init__(
        self,
        *,
        seed: Any,
        org_id: uuid.UUID,
        project_id: uuid.UUID,
        document_ids: list[str],
        fail_names: set[str] | None = None,
        fail_documents: set[tuple[str, str]] | None = None,
        crash_names: set[str] | None = None,
        cancel_on: str | None = None,
    ) -> None:
        self.seed = seed
        self.org_id = org_id
        self.project_id = project_id
        self.document_ids = document_ids
        self.fail_names = fail_names or set()
        self.fail_documents = fail_documents or set()
        self.crash_names = crash_names or set()
        self.cancel_on = cancel_on
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, name: str, kwargs: dict[str, Any], timeout_s: int) -> dict[str, Any]:
        del timeout_s
        self.calls.append((name, kwargs))
        if name == self.cancel_on:
            self.seed.set_run_status(self.org_id, self.project_id, "cancelled")
        if name in self.crash_names:
            raise Crash(f"worker died in {name}")
        document_id = str(kwargs.get("document_id") or "")
        if name in self.fail_names or (name, document_id) in self.fail_documents:
            raise RuntimeError(f"{name} is dead")
        return _result_for(name, kwargs, self.document_ids)

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]

    def count(self, name: str) -> int:
        return sum(1 for called, _ in self.calls if called == name)


def _install(
    monkeypatch: pytest.MonkeyPatch,
    steps: FakeSteps,
    *,
    rules_result: Callable[[], dict[str, Any]] | None = None,
) -> None:
    monkeypatch.setattr(graph_flow, "run_step", steps)
    monkeypatch.setattr(
        graph_flow,
        "run_rules_step",
        lambda state: (rules_result or (lambda: {"status": "succeeded", "degraded_level": 0}))(),
    )


def _run(org_id: uuid.UUID, project_id: uuid.UUID, run_no: int = 1) -> dict[str, Any]:
    return run_project.apply(
        kwargs={
            "org_id": str(org_id),
            "actor": "svc:test",
            "project_id": str(project_id),
            "run_no": run_no,
            "trace_id": uuid.uuid4().hex,
        }
    ).get(disable_sync_subtasks=False)


# --------------------------------------------------------------------------- AC1 / AC2 / AC3


def test_all_steps_succeed_then_interrupt_for_review(seed: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """AC1: success -> reviewing + project_runs.status=interrupted."""
    org_id = seed.org()
    project_id = seed.project(org_id, status="created")
    seed.run(org_id, project_id)
    document_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    steps = FakeSteps(seed=seed, org_id=org_id, project_id=project_id, document_ids=document_ids)
    _install(monkeypatch, steps)

    result = _run(org_id, project_id)

    assert result == {"final_status": "reviewing", "interrupted": True}
    project = seed.project_row(org_id, project_id)
    assert project.status == "reviewing"
    assert project.completeness == "complete"
    assert seed.run_row(org_id, project_id).status == "interrupted"
    assert steps.names() == [
        "ingest.collect_project",
        "parse.parse_document",
        "parse.parse_document",
        "extract.extract_document",
        "extract.extract_document",
        "extract.resolve_project",
        "registry.enrich_project",
        "graph.build_project",
    ]


def test_one_document_dead_does_not_block(seed: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """AC2: one dead parse task -> continue, completeness=incomplete, still reviewing."""
    org_id = seed.org()
    project_id = seed.project(org_id, status="created")
    seed.run(org_id, project_id)
    document_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    steps = FakeSteps(
        seed=seed,
        org_id=org_id,
        project_id=project_id,
        document_ids=document_ids,
        fail_documents={("parse.parse_document", document_ids[0])},
    )
    _install(monkeypatch, steps)

    result = _run(org_id, project_id)

    assert result == {"final_status": "reviewing", "interrupted": True}
    project = seed.project_row(org_id, project_id)
    assert project.status == "reviewing"
    assert project.completeness == "incomplete"
    assert seed.run_row(org_id, project_id).status == "interrupted"
    assert steps.count("parse.parse_document") == 2
    assert steps.count("extract.extract_document") == 2


def test_ingest_step_failure_makes_project_partial(seed: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """AC3: ingest as a whole fails -> project partial."""
    org_id = seed.org()
    project_id = seed.project(org_id, status="created")
    seed.run(org_id, project_id)
    steps = FakeSteps(
        seed=seed,
        org_id=org_id,
        project_id=project_id,
        document_ids=[],
        fail_names={"ingest.collect_project"},
    )
    _install(monkeypatch, steps)

    result = _run(org_id, project_id)

    assert result == {"final_status": "partial", "interrupted": False}
    assert seed.project_row(org_id, project_id).status == "partial"
    assert seed.run_row(org_id, project_id).status == "failed"
    assert steps.names() == ["ingest.collect_project"]


# --------------------------------------------------------------------------- AC6 cancellation


def test_cancel_is_noticed_at_the_next_node(seed: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """AC6: cancellation during parse -> no extract call, run cancelled, project partial."""
    org_id = seed.org()
    project_id = seed.project(org_id, status="created")
    seed.run(org_id, project_id)
    document_ids = [str(uuid.uuid4())]
    steps = FakeSteps(
        seed=seed,
        org_id=org_id,
        project_id=project_id,
        document_ids=document_ids,
        cancel_on="parse.parse_document",
    )
    _install(monkeypatch, steps)

    result = _run(org_id, project_id)

    assert result == {"final_status": "partial", "interrupted": False}
    assert seed.project_row(org_id, project_id).status == "partial"
    assert seed.run_row(org_id, project_id).status == "cancelled"
    assert steps.count("parse.parse_document") == 1
    assert steps.count("extract.extract_document") == 0


# --------------------------------------------------------------------------- checkpoint restart


def test_cancel_before_review_stops_and_keeps_project_partial(
    seed: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancellation while rules finish is seen at the review node, before any transition."""
    org_id = seed.org()
    project_id = seed.project(org_id, status="created")
    seed.run(org_id, project_id)
    document_ids = [str(uuid.uuid4())]
    steps = FakeSteps(seed=seed, org_id=org_id, project_id=project_id, document_ids=document_ids)
    monkeypatch.setattr(graph_flow, "run_step", steps)

    def rules_then_cancel(state: Any) -> dict[str, Any]:
        seed.set_run_status(org_id, project_id, "cancelled")
        return {"status": "succeeded", "degraded_level": 0}

    monkeypatch.setattr(graph_flow, "run_rules_step", rules_then_cancel)

    result = _run(org_id, project_id)

    assert result == {"final_status": "partial", "interrupted": False}
    assert seed.project_row(org_id, project_id).status == "partial"
    assert seed.run_row(org_id, project_id).status == "cancelled"


def test_cancel_after_resume_before_finalize_keeps_project_partial(
    seed: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancellation after review resume is caught by finalize; no done transition, no exception."""
    org_id = seed.org()
    project_id = seed.project(org_id, status="created")
    seed.run(org_id, project_id)
    document_ids = [str(uuid.uuid4())]
    steps = FakeSteps(seed=seed, org_id=org_id, project_id=project_id, document_ids=document_ids)
    _install(monkeypatch, steps)
    config = {"configurable": {"thread_id": graph_flow.thread_id(project_id, 1)}}
    initial = {
        "project_id": str(project_id),
        "org_id": str(org_id),
        "run_no": 1,
        "actor": "svc:test",
        "trace_id": uuid.uuid4().hex,
        "document_ids": [],
        "issues": [],
        "degrade": [],
        "completeness": "complete",
        "halted": False,
    }

    with postgres_checkpointer() as checkpointer, task_context(org_id, "svc:test", project_id=project_id):
        graph = build_graph(checkpointer, interrupt_before=("finalize",))
        graph.invoke(initial, config)  # stops in review's interrupt()
        graph.invoke(Command(resume={"action": "review_complete"}), config)  # stops before finalize
        assert seed.project_row(org_id, project_id).status == "reviewing"
        seed.set_run_status(org_id, project_id, "cancelled")
        graph.invoke(None, config)

    assert seed.project_row(org_id, project_id).status == "partial"
    assert seed.run_row(org_id, project_id).status == "cancelled"


def test_review_complete_resume_finalizes_the_run(seed: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The checkpointed review interrupt is resumed with Command(resume=...) and finalize runs."""
    org_id = seed.org()
    project_id = seed.project(org_id, status="created")
    seed.run(org_id, project_id)
    document_ids = [str(uuid.uuid4())]
    steps = FakeSteps(seed=seed, org_id=org_id, project_id=project_id, document_ids=document_ids)
    _install(monkeypatch, steps)
    assert _run(org_id, project_id) == {"final_status": "reviewing", "interrupted": True}

    result = resume_project.apply(
        kwargs={
            "org_id": str(org_id),
            "actor": "user:reviewer",
            "project_id": str(project_id),
            "run_no": 1,
            "resume_seq": 1,
            "resume": {"action": "review_complete"},
            "trace_id": uuid.uuid4().hex,
        }
    ).get(disable_sync_subtasks=False)

    assert result == {"final_status": "done", "interrupted": False}
    assert seed.project_row(org_id, project_id).status == "done"
    assert seed.run_row(org_id, project_id).status == "succeeded"


def test_worker_restart_resumes_from_checkpoint(seed: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Edge case: a crashed worker continues from the checkpoint; successful steps do not re-run."""
    org_id = seed.org()
    project_id = seed.project(org_id, status="created")
    seed.run(org_id, project_id)
    document_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    steps = FakeSteps(
        seed=seed,
        org_id=org_id,
        project_id=project_id,
        document_ids=document_ids,
        crash_names={"extract.resolve_project"},
    )
    _install(monkeypatch, steps)
    config = {"configurable": {"thread_id": graph_flow.thread_id(project_id, 1)}}
    initial = {
        "project_id": str(project_id),
        "org_id": str(org_id),
        "run_no": 1,
        "actor": "svc:test",
        "trace_id": uuid.uuid4().hex,
        "document_ids": [],
        "issues": [],
        "degrade": [],
        "completeness": "complete",
        "halted": False,
    }

    with postgres_checkpointer() as checkpointer, task_context(org_id, "svc:test", project_id=project_id):
        graph = build_graph(checkpointer)
        with pytest.raises(Crash):
            graph.invoke(initial, config)
        # The worker comes back with the same thread_id and no new input.
        steps.crash_names.clear()
        graph.invoke(None, config)

    assert steps.count("ingest.collect_project") == 1
    assert steps.count("parse.parse_document") == 2
    assert steps.count("extract.extract_document") == 2
    assert seed.project_row(org_id, project_id).status == "reviewing"
    assert seed.run_row(org_id, project_id).status == "interrupted"


def test_kyb_pipeline_skips_exchange_ingest_and_preserves_incomplete_registry(
    seed: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org_id = seed.org()
    project_id = seed.project(org_id, scenario="kyb")
    seed.run(org_id, project_id)
    steps = FakeSteps(seed=seed, org_id=org_id, project_id=project_id, document_ids=[])

    def kyb_steps(name: str, kwargs: dict[str, Any], timeout: int) -> dict[str, Any]:
        result = steps(name, kwargs, timeout)
        if name == "registry.enrich_project":
            result.update(kyb_incomplete=True, kyb_reason="subject not verified")
        return result

    monkeypatch.setattr(graph_flow, "run_step", kyb_steps)
    monkeypatch.setattr(
        graph_flow, "run_rules_step", lambda state: {"status": "succeeded", "degraded_level": 0}
    )
    assert _run(org_id, project_id) == {"final_status": "reviewing", "interrupted": True}
    assert steps.names() == ["registry.enrich_project", "graph.build_project"]
    assert seed.project_row(org_id, project_id).completeness == "incomplete"


def test_kyb_pipeline_marks_incomplete_ubo_result(seed: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    org_id = seed.org()
    project_id = seed.project(org_id, scenario="kyb")
    seed.run(org_id, project_id)
    steps = FakeSteps(seed=seed, org_id=org_id, project_id=project_id, document_ids=[])
    _install(monkeypatch, steps, rules_result=lambda: {"status": "succeeded", "incomplete": True})
    _run(org_id, project_id)
    assert seed.project_row(org_id, project_id).completeness == "incomplete"


def test_kyb_rules_call_ubo_after_graph(seed: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import contextmanager

    org_id = seed.org()
    project_id = seed.project(org_id, scenario="kyb")
    calls: list[tuple[str, dict[str, Any]]] = []

    class Response:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {"incomplete": True, "degraded_level": 0}

    class Http:
        def post(self, path: str, *, json: dict[str, Any]) -> Response:
            calls.append((path, json))
            return Response()

    @contextmanager
    def fake_client(name: str, **_kwargs: Any) -> Any:
        assert name == "rules"
        yield Http()

    monkeypatch.setattr(graph_flow, "client", fake_client)
    state: Any = {"org_id": str(org_id), "project_id": str(project_id), "actor": "svc:test"}
    result = graph_flow.run_rules_step(state)
    assert calls == [("/internal/rules/ubo", {"project_id": str(project_id), "persist": True})]
    assert result["status"] == "succeeded"
    assert result["incomplete"] is True


def test_kyb_pipeline_does_not_process_linked_documents_as_exchange_files(
    seed: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org_id = seed.org()
    project_id = seed.project(org_id, scenario="kyb")
    seed.document(org_id, project_id)
    seed.run(org_id, project_id)
    steps = FakeSteps(seed=seed, org_id=org_id, project_id=project_id, document_ids=[])
    _install(monkeypatch, steps)
    _run(org_id, project_id)
    assert steps.names() == ["extract.resolve_project", "registry.enrich_project", "graph.build_project"]
    assert seed.project_row(org_id, project_id).completeness == "incomplete"


def test_kyb_rules_rejects_invalid_upstream_result(seed: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import contextmanager

    from nexus_common.errors import NexusError

    org_id = seed.org()
    project_id = seed.project(org_id, scenario="kyb")

    class Response:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {"owners": []}

    class Http:
        def post(self, path: str, *, json: dict[str, Any]) -> Response:
            return Response()

    @contextmanager
    def fake_client(name: str, **_kwargs: Any) -> Any:
        yield Http()

    monkeypatch.setattr(graph_flow, "client", fake_client)
    state: Any = {"org_id": str(org_id), "project_id": str(project_id), "actor": "svc:test"}
    with pytest.raises(NexusError):
        graph_flow.run_rules_step(state)
