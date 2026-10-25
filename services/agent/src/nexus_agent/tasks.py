"""Celery tasks. Names, args and returns are fixed by contracts/tasks.yaml."""

from __future__ import annotations

import uuid

from celery import Task

from nexus_agent.graph_flow import TASK_VERSION, execute_run, postgres_checkpointer
from nexus_common.celery_app import app
from nexus_common.context import task_context
from nexus_common.errors import NexusError
from nexus_common.tasks import begin, finish
from nexus_common.tasks import task_key as make_task_key

RUN_TASK_KEY_TEMPLATE = "{project_id}:run:{run_no}:v" + str(TASK_VERSION)
RESUME_TASK_KEY_TEMPLATE = "{project_id}:resume:{run_no}:{resume_seq}:v" + str(TASK_VERSION)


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


__all__: list[str] = ["resume_project", "run_project"]
