"""Celery tasks. Names, args and returns are fixed by contracts/tasks.yaml."""

from celery import Task

from nexus_common.celery_app import app


@app.task(name="parse.parse_document", bind=True, acks_late=True)
def parse_document(
    self: Task, *, org_id: str, actor: str, project_id: str, run_no: int, trace_id: str, document_id: str
) -> dict:
    """Contract: contracts/tasks.yaml#parse.parse_document."""
    raise NotImplementedError("parse.parse_document")
