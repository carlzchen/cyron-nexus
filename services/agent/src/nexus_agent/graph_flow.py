"""LangGraph orchestration for one project run (architecture.md section 5, plan.md T20).

Nodes, in order::

    ingest -> parse -> extract -> resolve -> enrich -> graph -> rules -> review -> finalize

``review`` calls LangGraph ``interrupt()``; ``agent.run_project`` returns with
``interrupted=True`` and the project in ``reviewing``.  ``agent.resume_project`` invokes the same
checkpointed thread with ``Command(resume=...)`` and ``finalize`` moves the project to ``done``.

Step tasks are dispatched with :func:`nexus_common.tasks.run_step`.  Tests replace that module
attribute with a fake, so this module never needs a broker in the test suite.

Degradation contract (contracts/tasks.yaml#agent.run_project):

* a single per-document parse/extract task that dies is recorded as an issue and the other
  documents continue; ``projects.completeness`` becomes ``incomplete``;
* only a whole step failing (every document dead, or ingest/resolve/enrich/graph/rules) stops the
  run and leaves the project ``partial``;
* a cancelled run is noticed before every node; the run stays ``cancelled`` and the project is
  ``partial``.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from loguru import logger
from sqlalchemy import select, update

from nexus_agent.service.runs import RULES_HTTP_TIMEOUT_S, rule_set_codes
from nexus_common import projects
from nexus_common.auth import Principal, encode_principal_header
from nexus_common.db import session_scope
from nexus_common.documents import superseded_in_project
from nexus_common.errors import NexusError
from nexus_common.http import client, outbound_principal
from nexus_common.models import Project, ProjectDocument, ProjectRun
from nexus_common.tasks import run_step

TASK_VERSION = 1

#: contracts/tasks.yaml timeouts, kept here so a fake run_step records the same call shape.
STEP_TIMEOUT_S: dict[str, int] = {
    "ingest.collect_project": 1800,
    "parse.parse_document": 1800,
    "extract.extract_document": 3600,
    "extract.resolve_project": 1200,
    "registry.enrich_project": 1800,
    "graph.build_project": 1200,
}
RULES_TIMEOUT_S = 1800

#: Scenario -> ruleset mapping lives in ``nexus_agent.service.runs`` (``rule_set_codes``), together with the
#: supplemental ``cn_private`` run for projects with private material.

STEP_BY_STATUS: dict[str, str] = {
    "ingesting": "ingest",
    "parsing": "parse",
    "extracting": "extract",
    "enriching": "enrich",
    "graphing": "graph",
    "ruling": "rules",
    "reviewing": "review",
}


class AgentState(TypedDict, total=False):
    """Checkpointed state (plan.md T20)."""

    project_id: str
    org_id: str
    run_no: int
    actor: str
    trace_id: str
    document_ids: list[str]
    issues: list[dict[str, Any]]
    degrade: list[dict[str, Any]]
    completeness: str
    halted: bool
    final_status: str


# --------------------------------------------------------------------------- checkpoint / driver


def checkpoint_conn_string(database_url: str) -> str:
    """SQLAlchemy URL -> libpq URL with ``search_path=langgraph`` (architecture.md 5)."""
    url = database_url.replace("postgresql+psycopg://", "postgresql://")
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}options=-csearch_path%3Dlanggraph"


@contextmanager
def postgres_checkpointer() -> Iterator[Any]:
    """Open a ``PostgresSaver`` against the langgraph schema.

    Table creation is bootstrap's job (``nexus_common.bootstrap.setup_langgraph``); workers never
    issue DDL on each task.
    """
    from langgraph.checkpoint.postgres import PostgresSaver

    from nexus_common.config import get_settings

    with PostgresSaver.from_conn_string(checkpoint_conn_string(get_settings().database_url)) as saver:
        yield saver


def thread_id(project_id: uuid.UUID | str, run_no: int) -> str:
    return f"{project_id}:{run_no}"


def build_graph(
    checkpointer: Any = None,
    *,
    interrupt_before: tuple[str, ...] = (),
) -> Any:
    """Compile the M1 graph. ``interrupt_before`` exists only so tests can stop between nodes."""
    builder = StateGraph(AgentState)
    builder.add_node("ingest", ingest_node)
    builder.add_node("parse", parse_node)
    builder.add_node("extract", extract_node)
    builder.add_node("resolve", resolve_node)
    builder.add_node("enrich", enrich_node)
    builder.add_node("graph", graph_node)
    builder.add_node("rules", rules_node)
    builder.add_node("review", review_node)
    builder.add_node("finalize", finalize_node)

    builder.add_edge(START, "ingest")
    for node, following in (
        ("ingest", "parse"),
        ("parse", "extract"),
        ("extract", "resolve"),
        ("resolve", "enrich"),
        ("enrich", "graph"),
        ("graph", "rules"),
        ("rules", "review"),
    ):
        builder.add_conditional_edges(
            node,
            _route_after,
            {"continue": following, "halt": END},
        )
    builder.add_edge("review", "finalize")
    builder.add_edge("finalize", END)
    return builder.compile(checkpointer=checkpointer, interrupt_before=list(interrupt_before))


def _route_after(state: AgentState) -> str:
    return "halt" if state.get("halted") else "continue"


def execute_run(
    *,
    org_id: uuid.UUID,
    project_id: uuid.UUID,
    run_no: int,
    actor: str,
    trace_id: str,
    checkpointer: Any,
    resume: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Invoke (or resume) the checkpointed graph and return the contract result.

    A redelivered ``run_project`` continues from the last checkpoint instead of replaying the
    already successful nodes (worker restart edge case).
    """
    graph = build_graph(checkpointer)
    config = {"configurable": {"thread_id": thread_id(project_id, run_no)}}
    if resume is not None:
        graph.invoke(Command(resume=resume), config)
    else:
        snapshot = graph.get_state(config)
        if snapshot.next:
            graph.invoke(None, config)
        else:
            initial: AgentState = {
                "project_id": str(project_id),
                "org_id": str(org_id),
                "run_no": run_no,
                "actor": actor,
                "trace_id": trace_id,
                "document_ids": [],
                "issues": [],
                "degrade": [],
                "completeness": "complete",
                "halted": False,
            }
            graph.invoke(initial, config)

    with session_scope(org_id) as session:
        project_status = session.execute(
            select(Project.status).where(Project.id == project_id, Project.is_deleted == 0)
        ).scalar_one_or_none()
        run_status = session.execute(
            select(ProjectRun.status).where(
                ProjectRun.project_id == project_id,
                ProjectRun.run_no == run_no,
                ProjectRun.is_deleted == 0,
            )
        ).scalar_one_or_none()
    if project_status is None or run_status is None:  # pragma: no cover - defensive
        raise NexusError("PROJECT_NOT_FOUND", f"project {project_id} has no run {run_no}")
    return {"final_status": project_status, "interrupted": run_status == "interrupted"}


# --------------------------------------------------------------------------- DB helpers


def _org(state: AgentState) -> uuid.UUID:
    return uuid.UUID(state["org_id"])


def _project(state: AgentState) -> uuid.UUID:
    return uuid.UUID(state["project_id"])


def _run_no(state: AgentState) -> int:
    return int(state["run_no"])


def _project_status(state: AgentState) -> str:
    with session_scope(_org(state)) as session:
        status = session.execute(
            select(Project.status).where(Project.id == _project(state), Project.is_deleted == 0)
        ).scalar_one_or_none()
    if status is None:
        raise NexusError("PROJECT_NOT_FOUND", f"project {state['project_id']} not found")
    return status


def _run_status(state: AgentState) -> str | None:
    with session_scope(_org(state)) as session:
        return session.execute(
            select(ProjectRun.status).where(
                ProjectRun.project_id == _project(state),
                ProjectRun.run_no == _run_no(state),
                ProjectRun.is_deleted == 0,
            )
        ).scalar_one_or_none()


def _transition_to(state: AgentState, target: str) -> bool:
    """Conditional project transition to ``target`` via common.projects (from status re-read).

    A concurrent actor may have moved the project to a status without a legal edge to ``target``;
    that is not a worker crash.  Re-read and report whether ``target`` is already the current status.
    """
    current = _project_status(state)
    if current == target:
        return True
    try:
        if projects.transition(_project(state), current, target):
            return True
    except ValueError as exc:
        logger.warning(
            "agent run {}: transition {} -> {} rejected: {}", _project(state), current, target, exc
        )
    # Somebody else may have advanced it; only a status that already matches is acceptable.
    return _project_status(state) == target


def _transition_to_partial(state: AgentState) -> None:
    """Leave the project partial without letting an illegal edge crash the task."""
    current = _project_status(state)
    if current == "partial":
        return
    try:
        if "partial" in projects.ALLOWED.get(current, set()):
            projects.transition(_project(state), current, "partial")
            return
        if current == "created":
            # A run cancelled before the first node still has to end with the project partial.
            projects.transition(_project(state), current, "ingesting")
            projects.transition(_project(state), "ingesting", "partial")
    except ValueError as exc:
        logger.warning("agent run {}: could not mark {} partial: {}", _project(state), current, exc)


def _set_run_status(state: AgentState, status: str, *, finished: bool = False) -> None:
    from datetime import UTC, datetime

    values: dict[str, Any] = {"status": status, "updated_by": state.get("actor", "svc:agent")}
    if finished:
        values["finished_at"] = datetime.now(UTC)
    with session_scope(_org(state)) as session:
        session.execute(
            update(ProjectRun)
            .where(
                ProjectRun.project_id == _project(state),
                ProjectRun.run_no == _run_no(state),
                ProjectRun.is_deleted == 0,
            )
            .values(**values)
        )


def _set_completeness(state: AgentState) -> None:
    with session_scope(_org(state)) as session:
        session.execute(
            update(Project)
            .where(Project.id == _project(state), Project.is_deleted == 0)
            .values(
                completeness=state.get("completeness", "complete"),
                updated_by=state.get("actor", "svc:agent"),
            )
        )


def _record_degrade(state: AgentState, component: str, result: dict[str, Any]) -> list[dict[str, Any]]:
    """Persist the highest level and return the grown ``degrade`` state list."""
    try:
        level = int(result.get("degraded_level") or 0)
    except (TypeError, ValueError):
        level = 0
    recorded = list(state.get("degrade", []))
    if level <= 0:
        return recorded
    projects.raise_degraded_level(_project(state), level)
    entry = {"level": level, "component": component}
    recorded.append(entry)
    with session_scope(_org(state)) as session:
        run = session.execute(
            select(ProjectRun).where(
                ProjectRun.project_id == _project(state),
                ProjectRun.run_no == _run_no(state),
                ProjectRun.is_deleted == 0,
            )
        ).scalar_one_or_none()
        if run is not None:
            run.degrade_reasons = [*(run.degrade_reasons or []), entry]
    return recorded


def _halt_cancelled(state: AgentState) -> dict[str, Any]:
    _transition_to_partial(state)
    logger.info("agent run {} cancelled before the next node", thread_id(_project(state), _run_no(state)))
    return {"halted": True, "final_status": "partial"}


def _halt_failed(
    state: AgentState,
    step: str,
    exc: BaseException,
    issues: list[dict[str, Any]],
) -> dict[str, Any]:
    if _run_status(state) == "cancelled":
        # A cancellation that raced with the failing step wins: the run must stay cancelled.
        return _halt_cancelled(state)
    logger.warning("agent run {}: step {} failed: {}: {}", _project(state), step, type(exc).__name__, exc)
    _set_run_status(state, "failed", finished=True)
    _transition_to_partial(state)
    issue = {
        "step": step,
        "error": type(exc).__name__,
        "message": str(exc)[:500],
    }
    return {
        "halted": True,
        "final_status": "partial",
        "issues": [*issues, issue],
    }


def _before_node(state: AgentState, target: str) -> bool:
    """Stop a cancelled run before touching the project, otherwise advance to the node status."""
    if _run_status(state) == "cancelled":
        return False
    _transition_to(state, target)
    return True


def _common_kwargs(state: AgentState) -> dict[str, Any]:
    return {
        "org_id": state["org_id"],
        "actor": state["actor"],
        "project_id": state["project_id"],
        "run_no": _run_no(state),
        "trace_id": state["trace_id"],
    }


# --------------------------------------------------------------------------- step / rules ports


def _post_rules(http: Any, state: AgentState, rule_set_code: str) -> dict[str, Any]:
    body = {"project_id": state["project_id"], "rule_set_code": rule_set_code}
    response = http.post("/internal/rules/runs", json=body)
    if response.status_code >= 400:
        raise NexusError(
            "INTERNAL_ERROR",
            f"rules run for project {state['project_id']} returned {response.status_code}",
        )
    payload = response.json()
    if not isinstance(payload, dict):
        raise NexusError("LLM_OUTPUT_INVALID", "rules service returned a non-object")
    return payload


def run_rules_step(state: AgentState) -> dict[str, Any]:
    """Call rules synchronously (architecture.md 5: node rules -> HTTP rules POST).

    The scenario ruleset runs first; a project with private (uploaded) material then runs
    ``cn_private`` (T97/F5).  The scenario payload is returned, so a failing supplemental ruleset
    is logged but never turns the scenario result into a failure.
    """
    with session_scope(_org(state)) as session:
        scenario = session.execute(
            select(Project.scenario).where(Project.id == _project(state), Project.is_deleted == 0)
        ).scalar_one()
        codes = rule_set_codes(session, _project(state), scenario)
    principal = Principal(
        user_id=None,
        org_id=_org(state),
        org_code="",
        roles=frozenset(),
        group_codes=frozenset(),
        actor=state.get("actor", "svc:agent"),
    )
    with client("rules", read_timeout_s=RULES_HTTP_TIMEOUT_S) as http:
        with outbound_principal(lambda: encode_principal_header(principal)):
            if scenario == "kyb":
                response = http.post(
                    "/internal/rules/ubo", json={"project_id": state["project_id"], "persist": True}
                )
                if response.status_code >= 400:
                    raise NexusError("INTERNAL_ERROR", f"KYB UBO calculation returned {response.status_code}")
                payload = response.json()
                if not isinstance(payload, dict) or not isinstance(payload.get("incomplete"), bool):
                    raise NexusError("LLM_OUTPUT_INVALID", "KYB UBO calculation returned an invalid result")
                result = {**payload, "status": "succeeded"}
            else:
                result = _post_rules(http, state, codes[0])
            for code in codes[1:]:
                try:
                    _post_rules(http, state, code)
                except Exception as exc:
                    logger.warning(
                        "agent run {}: supplemental ruleset {} failed: {}: {}",
                        thread_id(_project(state), _run_no(state)),
                        code,
                        type(exc).__name__,
                        exc,
                    )
    return result


# --------------------------------------------------------------------------- nodes


def _project_scenario(state: AgentState) -> str:
    with session_scope(_org(state)) as session:
        return str(
            session.execute(
                select(Project.scenario).where(Project.id == _project(state), Project.is_deleted == 0)
            ).scalar_one()
        )


def ingest_node(state: AgentState) -> dict[str, Any]:
    if not _before_node(state, "ingesting"):
        return _halt_cancelled(state)
    issues = list(state.get("issues", []))
    if _project_scenario(state) == "kyb":
        # KYB is not an exchange project. Do not send its private materials through
        # the exchange prospectus pipeline; existing facts remain available to graph.
        with session_scope(_org(state)) as session:
            has_documents = (
                session.execute(
                    select(ProjectDocument.id)
                    .where(ProjectDocument.project_id == _project(state), ProjectDocument.is_deleted == 0)
                    .limit(1)
                ).first()
                is not None
            )
        if has_documents:
            issues.append({"step": "ingest", "reason": "kyb_documents_require_separate_processing"})
        return {
            "document_ids": [],
            "issues": issues,
            "completeness": "incomplete"
            if has_documents or state.get("completeness") == "incomplete"
            else "complete",
        }
    try:
        result = run_step(
            "ingest.collect_project",
            _common_kwargs(state),
            STEP_TIMEOUT_S["ingest.collect_project"],
        )
    except Exception as exc:
        return _halt_failed(state, "ingest", exc, issues)

    document_ids = [str(item) for item in result.get("document_ids", [])]
    missing = list(result.get("missing") or [])
    for item in missing:
        issues.append({"step": "ingest", "reason": item.get("reason"), "title": item.get("title")})
    completeness = "incomplete" if missing or state.get("completeness") == "incomplete" else "complete"
    return {
        "document_ids": document_ids,
        "issues": issues,
        "completeness": completeness,
        "degrade": _record_degrade(state, "ingest", result),
    }


def _document_step(
    state: AgentState,
    *,
    task_name: str,
    step: str,
    document_ids: list[str],
    result_ok: Callable[[dict[str, Any]], bool] | None = None,
) -> tuple[list[dict[str, Any]], int, list[dict[str, Any]]]:
    """Run one task per document; a dead document is recorded, the siblings continue."""
    issues = list(state.get("issues", []))
    degrade = list(state.get("degrade", []))
    dead = 0
    for document_id in document_ids:
        kwargs = {**_common_kwargs(state), "document_id": document_id}
        try:
            result = run_step(task_name, kwargs, STEP_TIMEOUT_S[task_name])
        except Exception as exc:
            dead += 1
            issues.append(
                {
                    "step": step,
                    "document_id": document_id,
                    "error": type(exc).__name__,
                    "message": str(exc)[:500],
                }
            )
            continue
        if result_ok is not None and not result_ok(result):
            dead += 1
            issues.append(
                {
                    "step": step,
                    "document_id": document_id,
                    "error": "failed",
                    "message": f"{step} reported a failed status",
                }
            )
        degrade = _record_degrade({**state, "degrade": degrade}, step, result)
    return issues, dead, degrade


def parse_node(state: AgentState) -> dict[str, Any]:
    if not _before_node(state, "parsing"):
        return _halt_cancelled(state)
    document_ids = list(state.get("document_ids", []))
    issues, dead, degrade = _document_step(
        state,
        task_name="parse.parse_document",
        step="parse",
        document_ids=document_ids,
        result_ok=lambda result: result.get("parse_status") != "failed",
    )
    if document_ids and dead == len(document_ids):
        failure = RuntimeError(f"all {len(document_ids)} documents failed to parse")
        return _halt_failed(state, "parse", failure, issues)
    completeness = "incomplete" if issues or state.get("completeness") == "incomplete" else "complete"
    return {"issues": issues, "degrade": degrade, "completeness": completeness}


def _extraction_document_ids(state: AgentState) -> list[str]:
    """All project documents except superseded prospectus versions (X17); those stay parsed, not extracted."""
    document_ids = list(state.get("document_ids", []))
    with session_scope(_org(state)) as session:
        stale = {str(item) for item in superseded_in_project(session, _project(state))}
    if stale:
        logger.info(
            "agent run {}: skipping extraction of {} superseded prospectus versions",
            thread_id(_project(state), _run_no(state)),
            len(stale & set(document_ids)),
        )
    return [document_id for document_id in document_ids if document_id not in stale]


def extract_node(state: AgentState) -> dict[str, Any]:
    if not _before_node(state, "extracting"):
        return _halt_cancelled(state)
    document_ids = _extraction_document_ids(state)
    issues, dead, degrade = _document_step(
        state,
        task_name="extract.extract_document",
        step="extract",
        document_ids=document_ids,
    )
    if document_ids and dead == len(document_ids):
        failure = RuntimeError(f"all {len(document_ids)} documents failed to extract")
        return _halt_failed(state, "extract", failure, issues)
    completeness = "incomplete" if issues or state.get("completeness") == "incomplete" else "complete"
    return {"issues": issues, "degrade": degrade, "completeness": completeness}


def _single_step_node(
    state: AgentState,
    *,
    target: str,
    task_name: str,
    step: str,
) -> dict[str, Any]:
    if not _before_node(state, target):
        return _halt_cancelled(state)
    try:
        result = run_step(task_name, _common_kwargs(state), STEP_TIMEOUT_S[task_name])
    except Exception as exc:
        return _halt_failed(state, step, exc, list(state.get("issues", [])))
    update: dict[str, Any] = {"degrade": _record_degrade(state, step, result)}
    if result.get("kyb_incomplete") is True:
        update["completeness"] = "incomplete"
        update["issues"] = [
            *state.get("issues", []),
            {"step": step, "reason": result.get("kyb_reason") or "kyb_registry_incomplete"},
        ]
    return update


def resolve_node(state: AgentState) -> dict[str, Any]:
    # resolve has no project status of its own: it runs while the project is still extracting.
    if not _before_node(state, "extracting"):
        return _halt_cancelled(state)
    if _project_scenario(state) == "kyb":
        with session_scope(_org(state)) as session:
            has_documents = (
                session.execute(
                    select(ProjectDocument.id)
                    .where(ProjectDocument.project_id == _project(state), ProjectDocument.is_deleted == 0)
                    .limit(1)
                ).first()
                is not None
            )
        if not has_documents:
            return {}
    try:
        result = run_step(
            "extract.resolve_project",
            _common_kwargs(state),
            STEP_TIMEOUT_S["extract.resolve_project"],
        )
    except Exception as exc:
        return _halt_failed(state, "resolve", exc, list(state.get("issues", [])))
    return {"degrade": _record_degrade(state, "resolve", result)}


def enrich_node(state: AgentState) -> dict[str, Any]:
    return _single_step_node(
        state,
        target="enriching",
        task_name="registry.enrich_project",
        step="enrich",
    )


def graph_node(state: AgentState) -> dict[str, Any]:
    return _single_step_node(
        state,
        target="graphing",
        task_name="graph.build_project",
        step="graph",
    )


def rules_node(state: AgentState) -> dict[str, Any]:
    if not _before_node(state, "ruling"):
        return _halt_cancelled(state)
    try:
        result = run_rules_step(state)
    except Exception as exc:
        return _halt_failed(state, "rules", exc, list(state.get("issues", [])))
    if result.get("status") != "succeeded":
        failure = RuntimeError("rules service reported status=failed")
        return _halt_failed(state, "rules", failure, list(state.get("issues", [])))
    update: dict[str, Any] = {"degrade": _record_degrade(state, "rules", result)}
    if result.get("incomplete") is True:
        update["completeness"] = "incomplete"
        update["issues"] = [*state.get("issues", []), {"step": "rules", "reason": "ubo_incomplete"}]
    return update


def review_node(state: AgentState) -> dict[str, Any]:
    if not _before_node(state, "reviewing"):
        return _halt_cancelled(state)
    _set_completeness(state)
    _set_run_status(state, "interrupted")
    decision = interrupt(
        {
            "project_id": state["project_id"],
            "run_no": _run_no(state),
            "action": "review_complete",
        }
    )
    if not isinstance(decision, dict) or decision.get("action") != "review_complete":
        raise NexusError("INVALID_PROJECT_STATE", "resume payload must be review_complete")
    return {}


def finalize_node(state: AgentState) -> dict[str, Any]:
    """Finish a resumed run, unless it was cancelled while review completion was in flight."""
    if _run_status(state) == "cancelled":
        return _halt_cancelled(state)
    if not _transition_to(state, "done"):
        # The project moved to partial/another status under us; never pretend it is done.
        logger.warning("agent run {} could not finalize to done", _project(state))
        if _run_status(state) != "cancelled":
            _set_run_status(state, "failed", finished=True)
        return {"halted": True, "final_status": _project_status(state)}
    _set_run_status(state, "succeeded", finished=True)
    return {"halted": False, "final_status": "done"}


__all__ = [
    "STEP_TIMEOUT_S",
    "AgentState",
    "build_graph",
    "checkpoint_conn_string",
    "execute_run",
    "postgres_checkpointer",
    "run_rules_step",
    "thread_id",
]
