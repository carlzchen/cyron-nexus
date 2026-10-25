"""Celery tasks. Names, args and returns are fixed by contracts/tasks.yaml."""

from __future__ import annotations

import uuid

from celery import Task

from nexus_common.celery_app import app
from nexus_common.context import task_context
from nexus_common.tasks import begin, finish
from nexus_common.tasks import task_key as make_task_key
from nexus_ingest.service.collect import collect_project_files

#: contracts/tasks.yaml version: part of the task_key, bumped by the planner on incompatible changes.
TASK_VERSION = 1
STEP = "ingest"
TASK_KEY_TEMPLATE = "{project_id}:ingest:run{run_no}:v" + str(TASK_VERSION)


def _as_uuid(value: str | uuid.UUID) -> uuid.UUID:
    return value if isinstance(value, uuid.UUID) else uuid.UUID(value)


@app.task(name="ingest.collect_project", bind=True, acks_late=True)
def collect_project(
    self: Task, *, org_id: str, actor: str, project_id: str, run_no: int, trace_id: str
) -> dict:
    """Contract: contracts/tasks.yaml#ingest.collect_project."""
    org_uuid = _as_uuid(org_id)
    project_uuid = _as_uuid(project_id)
    celery_id = str(self.request.id or "")
    task_key = make_task_key(TASK_KEY_TEMPLATE, project_id=str(project_uuid), run_no=run_no)
    with task_context(
        org_id=org_uuid,
        actor=actor,
        trace_id=trace_id,
        project_id=project_uuid,
        task_id=celery_id,
    ):
        cached = begin(
            task_key=task_key,
            step=STEP,
            org_id=org_uuid,
            project_id=project_uuid,
            celery_id=celery_id,
            run_no=run_no,
        )
        if cached is not None:
            return cached
        result = collect_project_files(
            org_id=org_uuid,
            project_id=project_uuid,
            run_no=run_no,
            trace_id=trace_id,
        )
        return finish(task_key=task_key, result=result)
