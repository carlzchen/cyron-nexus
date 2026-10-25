"""Celery tasks. Names, args and returns are fixed by contracts/tasks.yaml."""

from celery import Task

from nexus_common.celery_app import app


@app.task(name="agent.run_project", bind=True, acks_late=True)
def run_project(self: Task, *, org_id: str, actor: str, project_id: str, trace_id: str, run_no: int) -> dict:
    """Contract: contracts/tasks.yaml#agent.run_project."""
    raise NotImplementedError("agent.run_project")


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
    raise NotImplementedError("agent.resume_project")
