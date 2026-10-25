"""Celery tasks. Names, args and returns are fixed by contracts/tasks.yaml."""

from celery import Task

from nexus_common.celery_app import app


@app.task(name="extract.extract_document", bind=True, acks_late=True)
def extract_document(
    self: Task, *, org_id: str, actor: str, project_id: str, run_no: int, trace_id: str, document_id: str
) -> dict:
    """Contract: contracts/tasks.yaml#extract.extract_document."""
    raise NotImplementedError("extract.extract_document")


@app.task(name="extract.resolve_project", bind=True, acks_late=True)
def resolve_project(
    self: Task, *, org_id: str, actor: str, project_id: str, run_no: int, trace_id: str
) -> dict:
    """Contract: contracts/tasks.yaml#extract.resolve_project."""
    raise NotImplementedError("extract.resolve_project")
