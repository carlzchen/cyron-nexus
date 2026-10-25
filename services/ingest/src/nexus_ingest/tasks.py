"""Celery tasks. Names, args and returns are fixed by contracts/tasks.yaml."""

from __future__ import annotations

import uuid

from celery import Task

from nexus_common.celery_app import app
from nexus_common.context import task_context
from nexus_common.errors import TransientError
from nexus_ingest.service.collect import collect_project_files


def _as_uuid(value: str | uuid.UUID) -> uuid.UUID:
    return value if isinstance(value, uuid.UUID) else uuid.UUID(value)


@app.task(
    name="ingest.collect_project",
    bind=True,
    acks_late=True,
    autoretry_for=(TransientError,),
    retry_backoff=10,
    retry_backoff_max=300,
    retry_jitter=False,
    max_retries=3,
)
def collect_project(
    self: Task, *, org_id: str, actor: str, project_id: str, run_no: int, trace_id: str
) -> dict:
    """Contract: contracts/tasks.yaml#ingest.collect_project."""
    del self
    org_uuid = _as_uuid(org_id)
    project_uuid = _as_uuid(project_id)
    with task_context(
        org_id=org_uuid,
        actor=actor,
        trace_id=trace_id,
        project_id=project_uuid,
    ):
        return collect_project_files(
            org_id=org_uuid,
            project_id=project_uuid,
            run_no=run_no,
            trace_id=trace_id,
        )
