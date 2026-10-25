"""Celery tasks. Names, args and returns are fixed by contracts/tasks.yaml."""

from celery import Task

from nexus_common.celery_app import app


@app.task(name="graph.build_project", bind=True, acks_late=True)
def build_project(
    self: Task, *, org_id: str, actor: str, project_id: str, run_no: int, trace_id: str
) -> dict:
    """Contract: contracts/tasks.yaml#graph.build_project."""
    raise NotImplementedError("graph.build_project")
