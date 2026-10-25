"""Celery tasks. Names, args and returns are fixed by contracts/tasks.yaml."""

from celery import Task

from nexus_common.celery_app import app


@app.task(name="registry.enrich_project", bind=True, acks_late=True)
def enrich_project(
    self: Task, *, org_id: str, actor: str, project_id: str, run_no: int, trace_id: str
) -> dict:
    """Contract: contracts/tasks.yaml#registry.enrich_project."""
    raise NotImplementedError("registry.enrich_project")
