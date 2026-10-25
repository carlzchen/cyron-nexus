"""Celery task helpers (architecture.md 4.9, contracts/tasks.yaml). Worker-owned (task common-tasks)."""

from __future__ import annotations

import uuid
from typing import Any


def task_key(template: str, **values: Any) -> str:
    """Format a task_key template from contracts/tasks.yaml."""
    raise NotImplementedError("task common-tasks")


def begin(
    *, task_key: str, step: str, org_id: uuid.UUID, project_id: uuid.UUID, celery_id: str
) -> dict | None:
    """Upsert pipeline_tasks row to running (attempts+1). If a succeeded row with this key exists, return its
    saved result (caller must return it immediately). Otherwise return None."""
    raise NotImplementedError("task common-tasks")


def finish(*, task_key: str, result: dict) -> dict:
    """Mark succeeded and persist result (pipeline_tasks.last_error cleared). Returns result."""
    raise NotImplementedError("task common-tasks")


def fail(*, task_key: str, error: str, dead: bool) -> None:
    raise NotImplementedError("task common-tasks")


def run_step(name: str, kwargs: dict[str, Any], timeout_s: int) -> dict:
    """send_task(name, kwargs) on its queue (nexus_contracts.TASK_NAMES) and wait for the result.
    Only allowed inside agent-queue LangGraph nodes. Task failure -> raises the remote exception."""
    raise NotImplementedError("task common-tasks")


def run_steps(name: str, kwargs_list: list[dict[str, Any]], timeout_s: int) -> list[dict]:
    """Fan-out variant of run_step; returns results in input order; raises after all finish if any failed."""
    raise NotImplementedError("task common-tasks")
