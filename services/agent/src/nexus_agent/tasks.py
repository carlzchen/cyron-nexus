"""Celery tasks. Names, args and returns are fixed by contracts/tasks.yaml."""

from __future__ import annotations

import hashlib
import uuid
from typing import Any

from celery import Task

from nexus_agent.graph_flow import TASK_VERSION, execute_run, postgres_checkpointer
from nexus_common.celery_app import app
from nexus_common.context import task_context
from nexus_common.errors import NexusError
from nexus_common.tasks import begin, finish
from nexus_common.tasks import task_key as make_task_key

RUN_TASK_KEY_TEMPLATE = "{project_id}:run:{run_no}:v" + str(TASK_VERSION)
RESUME_TASK_KEY_TEMPLATE = "{project_id}:resume:{run_no}:{resume_seq}:v" + str(TASK_VERSION)
DRAFT_TASK_KEY_TEMPLATE = "{project_id}:draft:{inputs_digest}:v" + str(TASK_VERSION)
DRAFT_STEP = "draft"


def _celery_id(task: Task) -> str:
    return str(getattr(task.request, "id", None) or "")


@app.task(name="agent.run_project", bind=True, acks_late=True)
def run_project(self: Task, *, org_id: str, actor: str, project_id: str, run_no: int, trace_id: str) -> dict:
    """Contract: contracts/tasks.yaml#agent.run_project."""
    org_uuid = uuid.UUID(org_id)
    project_uuid = uuid.UUID(project_id)
    task_key = make_task_key(RUN_TASK_KEY_TEMPLATE, project_id=project_id, run_no=run_no)
    with task_context(org_uuid, actor, trace_id, project_uuid, _celery_id(self)):
        cached = begin(
            task_key=task_key,
            step="rules",
            org_id=org_uuid,
            project_id=project_uuid,
            celery_id=_celery_id(self),
            run_no=run_no,
        )
        if cached is not None:
            return cached
        with postgres_checkpointer() as checkpointer:
            result = execute_run(
                org_id=org_uuid,
                project_id=project_uuid,
                run_no=run_no,
                actor=actor,
                trace_id=trace_id,
                checkpointer=checkpointer,
            )
        return finish(task_key=task_key, result=result)


@app.task(name="agent.resume_project", bind=True, acks_late=True)
def resume_project(
    self: Task,
    *,
    org_id: str,
    actor: str,
    project_id: str,
    trace_id: str,
    run_no: int,
    resume_seq: int,
    resume: dict,
) -> dict:
    """Contract: contracts/tasks.yaml#agent.resume_project."""
    if resume.get("action") != "review_complete":
        raise NexusError("INVALID_PROJECT_STATE", "resume.action must be review_complete")
    org_uuid = uuid.UUID(org_id)
    project_uuid = uuid.UUID(project_id)
    task_key = make_task_key(
        RESUME_TASK_KEY_TEMPLATE,
        project_id=project_id,
        run_no=run_no,
        resume_seq=resume_seq,
    )
    with task_context(org_uuid, actor, trace_id, project_uuid, _celery_id(self)):
        cached = begin(
            task_key=task_key,
            step="rules",
            org_id=org_uuid,
            project_id=project_uuid,
            celery_id=_celery_id(self),
            run_no=run_no,
        )
        if cached is not None:
            return cached
        with postgres_checkpointer() as checkpointer:
            result = execute_run(
                org_id=org_uuid,
                project_id=project_uuid,
                run_no=run_no,
                actor=actor,
                trace_id=trace_id,
                checkpointer=checkpointer,
                resume=resume,
            )
        return finish(task_key=task_key, result=result)


@app.task(name="agent.refresh_private_kyb", bind=True, acks_late=True)
def refresh_private_kyb(
    self: Task, *, org_id: str, actor: str, project_id: str, run_no: int, trace_id: str, refresh_id: str
) -> dict[str, Any]:
    """Recompute private KYB inputs asynchronously after extraction commits."""
    from nexus_agent.service.runs import refresh_private_kyb as refresh
    from nexus_common.auth import Principal

    org_uuid, project_uuid = uuid.UUID(org_id), uuid.UUID(project_id)
    task_key = f"{project_id}:private_refresh:{uuid.UUID(refresh_id)}:v1"
    with task_context(org_uuid, actor, trace_id, project_uuid, _celery_id(self)):
        cached = begin(
            task_key=task_key,
            step="rules",
            org_id=org_uuid,
            project_id=project_uuid,
            celery_id=_celery_id(self),
            run_no=run_no,
        )
        if cached is not None:
            return cached
        principal = Principal(user_id=None, org_id=org_uuid, org_code="", actor=actor)
        return finish(task_key=task_key, result=refresh(principal, project_uuid, run_no, trace_id))


def draft_inputs_digest(export_id: str) -> str:
    """``inputs_digest`` of contracts/tasks.yaml#agent.draft_export.

    One export row is one immutable draft input set, so its id is the digest input; hashing keeps the
    task_key stable across retries (the celery id must not leak into it).
    """
    return hashlib.sha256(str(export_id).encode("utf-8")).hexdigest()[:16]


def _run_export_draft(
    org_id: uuid.UUID,
    actor: str,
    project_id: uuid.UUID,
    export_id: uuid.UUID,
) -> dict[str, Any]:
    """Load the export's template and delegate the whole build to ``service/exports``."""
    from nexus_agent.service import exports as exports_service
    from nexus_common.auth import Principal
    from nexus_common.db import session_scope
    from nexus_common.models import Export
    from nexus_contracts.generated.internal import ExportBuildRequest

    with session_scope(org_id) as session:
        export = session.get(Export, export_id)
        if export is None or export.is_deleted or export.project_id != project_id:
            raise NexusError("EXPORT_NOT_FOUND", f"export {export_id} not found in project {project_id}")
        template_id = export.template_id

    principal = Principal(user_id=None, org_id=org_id, org_code="", actor=actor)
    result = exports_service.build_export_request(
        principal,
        project_id,
        ExportBuildRequest(export_id=export_id, template_id=template_id),
    )
    return dict(result.model_dump(mode="json"))


@app.task(name="agent.draft_export", bind=True, acks_late=True)
def draft_export(
    self: Task,
    *,
    org_id: str,
    actor: str,
    project_id: str,
    export_id: str,
    run_no: int,
    trace_id: str,
) -> dict:
    """Contract: contracts/tasks.yaml#agent.draft_export."""
    org_uuid = uuid.UUID(org_id)
    project_uuid = uuid.UUID(project_id)
    export_uuid = uuid.UUID(export_id)
    task_key = make_task_key(
        DRAFT_TASK_KEY_TEMPLATE,
        project_id=project_id,
        inputs_digest=draft_inputs_digest(export_id),
    )
    with task_context(org_uuid, actor, trace_id, project_uuid, _celery_id(self)):
        cached = begin(
            task_key=task_key,
            step=DRAFT_STEP,
            org_id=org_uuid,
            project_id=project_uuid,
            celery_id=_celery_id(self),
            run_no=run_no,
        )
        if cached is not None:
            return cached
        result = _run_export_draft(org_uuid, actor, project_uuid, export_uuid)
        return finish(task_key=task_key, result=result)


@app.task(name="eval.run_suite", bind=True, acks_late=True)
def eval_run_suite(
    self: Task,
    *,
    org_id: str,
    actor: str,
    project_id: str,
    run_no: int,
    trace_id: str,
    suite: str,
    dataset_version: str,
    config: dict | None,
) -> dict:
    """Contract: contracts/tasks.yaml#eval.run_suite (platform scope: no ``pipeline_tasks`` rows).

    ``org_id``/``project_id`` are the contract's platform placeholders (zero UUID) and ``run_no`` is
    unused: the run is identified by ``eval_runs.id``. ``nexus_agent.eval_runner`` is imported inside
    the body so a missing eval installation fails this task (error_code=internal via
    ``nexus_common.celery_app._error_code``) without breaking task registration or app startup.
    """
    try:
        from nexus_agent.eval_runner import run_suite
    except ImportError as exc:  # eval harness not installed / import cycle at worker start
        raise NexusError("INTERNAL_ERROR", f"eval runner is unavailable: {exc}") from exc

    with task_context(None, actor, trace_id, None, _celery_id(self)):
        return dict(run_suite(suite, dataset_version, dict(config or {})))


__all__: list[str] = ["draft_export", "eval_run_suite", "resume_project", "run_project"]
