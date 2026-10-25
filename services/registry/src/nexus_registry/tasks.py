"""Celery tasks. Names, args and returns are fixed by contracts/tasks.yaml."""

from __future__ import annotations

import uuid
from typing import Any

from celery import Task

from nexus_common.celery_app import app
from nexus_registry.service.enrich import enrich_project as enrich


@app.task(name="registry.enrich_project", bind=True, acks_late=True)
def enrich_project(
    self: Task, *, org_id: str, actor: str, project_id: str, run_no: int, trace_id: str
) -> dict[str, Any]:
    """Contract: contracts/tasks.yaml#registry.enrich_project."""
    return enrich(
        org_id=uuid.UUID(org_id),
        actor=actor,
        project_id=uuid.UUID(project_id),
        run_no=run_no,
        trace_id=trace_id,
    )
