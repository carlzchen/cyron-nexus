"""Celery task helpers (architecture.md 4.9, contracts/tasks.yaml). Worker-owned (task common-tasks).

Every task starts with :func:`begin` and ends with :func:`finish` (or :func:`fail`):

* ``begin`` upserts the ``pipeline_tasks`` row for ``task_key`` and returns the saved result when the
  same key already succeeded, which makes a redelivered task a no-op.
* ``finish`` stores the task result so a later redelivery can short-circuit in ``begin``.
* ``fail`` records the failure; ``dead=True`` marks the task as dead (retries exhausted / DLQ).

``finish``/``fail`` take the org from :data:`nexus_common.context.org_id_var`, which Celery tasks bind
with :func:`nexus_common.context.task_context` on entry.

``run_step``/``run_steps`` are for agent-queue LangGraph nodes only: they dispatch another service's
task and wait for the result.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from celery.result import AsyncResult
from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from nexus_common.celery_app import app
from nexus_common.context import actor_var, org_id_var
from nexus_common.db import session_scope
from nexus_common.models import PipelineTask, Project
from nexus_contracts.constants import TASK_NAMES

#: Values accepted by the ``pipeline_tasks.error_code`` CHECK constraint (db/migrations/0001_init.up.sql).
ERROR_CODES: frozenset[str] = frozenset(
    {
        "http_error",
        "timeout",
        "circuit_open",
        "parse_failed",
        "llm_output_invalid",
        "local_model_unavailable",
        "upstream_unavailable",
        "oom",
        "internal",
    }
)


def _now() -> datetime:
    return datetime.now(UTC)


def _require_org() -> uuid.UUID:
    org_id = org_id_var.get()
    if org_id is None:
        raise RuntimeError("nexus_common.tasks needs task_context(org_id=...) around the call")
    return org_id


def task_key(template: str, **values: Any) -> str:
    """Format a task_key template from contracts/tasks.yaml.

    Missing placeholders raise ``KeyError``: an incomplete key must never be written to
    ``pipeline_tasks`` because it would collide across runs and documents.
    """
    return template.format(**values)


def begin(
    *,
    task_key: str,
    step: str,
    org_id: uuid.UUID,
    project_id: uuid.UUID,
    celery_id: str,
    run_no: int | None = None,
    document_id: uuid.UUID | None = None,
) -> dict | None:
    """Upsert pipeline_tasks row to running (attempts+1). If a succeeded row with this key exists, return its
    saved result (caller must return it immediately). Otherwise return None.

    ``run_no`` defaults to ``projects.current_run_no`` (data-model.md#projects). ``document_id`` is passed
    by the per-document steps (parse/extract) so ``GET /projects/{id}/issues`` and retries can attribute
    the task to a document.
    """
    actor = actor_var.get()
    with session_scope(org_id) as session:
        query = select(PipelineTask).where(PipelineTask.task_key == task_key)
        query = query.where(PipelineTask.is_deleted == 0).with_for_update()
        existing = session.execute(query).scalar_one_or_none()
        if existing is not None and existing.status == "succeeded":
            saved = existing.result
            return dict(saved) if isinstance(saved, dict) else {}

        if run_no is None:
            project_query = select(Project.current_run_no).where(Project.id == project_id)
            project_query = project_query.where(Project.is_deleted == 0)
            inferred_run_no = session.execute(project_query).scalar_one_or_none()
            if inferred_run_no is None:
                raise LookupError(f"project {project_id} not found for org {org_id}")
            # A task can run before the first project_runs row exists (e.g. direct task calls, tests):
            # pipeline_tasks.run_no must be >= 1, so a project that has never started counts as run 1.
            run_no = max(int(inferred_run_no), 1)

        now = _now()
        values: dict[str, Any] = {
            "org_id": org_id,
            "project_id": project_id,
            "run_no": run_no,
            "step": step,
            "task_key": task_key,
            "status": "running",
            "attempts": 1,
            "celery_id": celery_id,
            "started_at": now,
            "created_by": actor,
            "updated_by": actor,
        }
        on_conflict: dict[str, Any] = {
            "status": "running",
            "attempts": PipelineTask.attempts + 1,
            "step": step,
            "run_no": run_no,
            "celery_id": celery_id,
            "started_at": now,
            "finished_at": None,
            "error_code": None,
            "last_error": None,
            "updated_by": actor,
        }
        if document_id is not None:
            values["document_id"] = document_id
            on_conflict["document_id"] = document_id

        statement = pg_insert(PipelineTask).values(**values)
        statement = statement.on_conflict_do_update(
            index_elements=[PipelineTask.task_key],
            index_where=text("is_deleted = 0"),
            set_=on_conflict,
        )
        session.execute(statement)
        return None


def finish(*, task_key: str, result: dict) -> dict:
    """Mark succeeded and persist result (pipeline_tasks.last_error cleared). Returns result."""
    actor = actor_var.get()
    values: dict[str, Any] = {
        "status": "succeeded",
        "result": result,
        "error_code": None,
        "last_error": None,
        "finished_at": _now(),
        "updated_by": actor,
    }
    statement = update(PipelineTask).where(PipelineTask.task_key == task_key)
    statement = statement.where(PipelineTask.is_deleted == 0)
    statement = statement.values(**values).returning(PipelineTask.id)
    with session_scope(_require_org()) as session:
        updated = session.execute(statement).scalar_one_or_none()
        if updated is None:
            raise LookupError(f"pipeline task not found: {task_key}")
    return result


def fail(*, task_key: str, error: str, dead: bool) -> None:
    """Mark failed (or dead when retries are exhausted). ``error`` is kept verbatim in ``last_error`` and,
    when it is one of the ``pipeline_tasks.error_code`` values, also stored in ``error_code``."""
    actor = actor_var.get()
    values: dict[str, Any] = {
        "status": "dead" if dead else "failed",
        "last_error": error,
        "finished_at": _now(),
        "updated_by": actor,
    }
    if error in ERROR_CODES:
        values["error_code"] = error
    statement = update(PipelineTask).where(PipelineTask.task_key == task_key)
    statement = statement.where(PipelineTask.is_deleted == 0)
    statement = statement.values(**values).returning(PipelineTask.id)
    with session_scope(_require_org()) as session:
        updated = session.execute(statement).scalar_one_or_none()
        if updated is None:
            raise LookupError(f"pipeline task not found: {task_key}")


def _wait(celery_id: str, timeout_s: int) -> dict:
    """Block on one Celery result; the remote exception is re-raised unchanged."""
    payload: Any = AsyncResult(celery_id).get(timeout=timeout_s, disable_sync_subtasks=False)
    if payload is None:
        return {}
    if not isinstance(payload, dict):
        raise TypeError(f"task {celery_id} returned {type(payload).__name__}, expected dict")
    return payload


def run_step(name: str, kwargs: dict[str, Any], timeout_s: int) -> dict:
    """send_task(name, kwargs) on its queue (nexus_contracts.TASK_NAMES) and wait for the result.
    Only allowed inside agent-queue LangGraph nodes. Task failure -> raises the remote exception."""
    queue = TASK_NAMES[name]
    async_result = app.send_task(name, kwargs=kwargs, queue=queue)
    return _wait(async_result.id, timeout_s)


def run_steps(name: str, kwargs_list: list[dict[str, Any]], timeout_s: int) -> list[dict]:
    """Fan-out variant of run_step; returns results in input order; raises after all finish if any failed."""
    queue = TASK_NAMES[name]
    celery_ids = [app.send_task(name, kwargs=kwargs, queue=queue).id for kwargs in kwargs_list]
    results: list[dict] = []
    errors: list[Exception] = []
    for celery_id in celery_ids:
        try:
            results.append(_wait(celery_id, timeout_s))
        except Exception as exc:
            # Keep waiting for the siblings, then re-raise the first failure.
            results.append({})
            errors.append(exc)
    if errors:
        raise errors[0]
    return results
