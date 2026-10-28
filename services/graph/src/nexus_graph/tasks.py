"""Celery tasks. Names, args and returns are fixed by contracts/tasks.yaml."""

from __future__ import annotations

import hashlib
import uuid

from celery import Task

from nexus_common import tasks as common_tasks
from nexus_common.celery_app import app
from nexus_common.context import task_context
from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_graph import repo
from nexus_graph.service.build import build_project_graph

TASK_VERSION = 1


@app.task(name="graph.build_project", bind=True, acks_late=True)
def build_project(
    self: Task, *, org_id: str, actor: str, project_id: str, run_no: int, trace_id: str
) -> dict:
    """Contract: contracts/tasks.yaml#graph.build_project."""
    org_uuid = uuid.UUID(org_id)
    project_uuid = uuid.UUID(project_id)
    with task_context(org_uuid, actor, trace_id, project_uuid, _celery_id(self)):
        return _build_project(org_uuid, project_uuid, run_no, _celery_id(self))


def _celery_id(task: Task) -> str:
    return str(getattr(task.request, "id", None) or "")


def _inputs_digest(org_id: uuid.UUID, project_id: uuid.UUID) -> str:
    """Fingerprint visible document facts, issuer and current registry batches."""
    with session_scope(org_id) as session:
        project = repo.get_project(session, project_id)
        if project is None:
            raise NexusError("PROJECT_NOT_FOUND", "project not found")
        facts = repo.active_project_facts(session, project_id)
        entity_ids = repo.project_entity_ids(session, project, facts=facts)
        registry = repo.registry_facts_for_entities(session, entity_ids)
        parts = [f"issuer:{project.issuer_entity_id or ''}"]
        parts.extend(f"fact:{fact.id}:{fact.updated_at.isoformat()}" for fact in facts)
        parts.extend(f"registry:{fact.id}:{fact.updated_at.isoformat()}" for fact in registry)
        entities = repo.entities_by_ids(session, entity_ids)
        parts.extend(f"entity:{entity.id}:{entity.updated_at.isoformat()}" for entity in entities.values())
    return hashlib.sha256("|".join(sorted(parts)).encode("utf-8")).hexdigest()[:16]


def _build_project(org_id: uuid.UUID, project_id: uuid.UUID, run_no: int, celery_id: str) -> dict:
    task_key = f"{project_id}:graph:{_inputs_digest(org_id, project_id)}:v{TASK_VERSION}"
    cached = common_tasks.begin(
        task_key=task_key,
        step="graph",
        org_id=org_id,
        project_id=project_id,
        celery_id=celery_id,
    )
    if cached is not None:
        return cached

    result = build_project_graph(
        org_id=org_id,
        project_id=project_id,
        run_no=run_no,
        trace_id="",
    )
    common_tasks.finish(task_key=task_key, result=result)
    return result
