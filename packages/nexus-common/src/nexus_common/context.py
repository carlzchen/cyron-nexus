"""Request / task context propagated through contextvars (architecture.md 4.2, 4.5). Planner-owned."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

trace_id_var: ContextVar[str] = ContextVar("trace_id", default="")
org_id_var: ContextVar[uuid.UUID | None] = ContextVar("org_id", default=None)
actor_var: ContextVar[str] = ContextVar("actor", default="svc:unknown")
project_id_var: ContextVar[uuid.UUID | None] = ContextVar("project_id", default=None)
task_id_var: ContextVar[str] = ContextVar("task_id", default="")


def new_trace_id() -> str:
    return uuid.uuid4().hex


@dataclass(frozen=True)
class Ctx:
    trace_id: str
    org_id: uuid.UUID | None
    actor: str
    project_id: uuid.UUID | None
    task_id: str


def current() -> Ctx:
    return Ctx(trace_id_var.get(), org_id_var.get(), actor_var.get(), project_id_var.get(), task_id_var.get())


@contextmanager
def task_context(
    org_id: uuid.UUID | str | None,
    actor: str,
    trace_id: str | None = None,
    project_id: uuid.UUID | str | None = None,
    task_id: str = "",
) -> Iterator[Ctx]:
    """Bind context for a Celery task or background job; restores previous values on exit."""
    tokens = [
        trace_id_var.set(trace_id or new_trace_id()),
        org_id_var.set(uuid.UUID(str(org_id)) if org_id else None),
        actor_var.set(actor),
        project_id_var.set(uuid.UUID(str(project_id)) if project_id else None),
        task_id_var.set(task_id),
    ]
    try:
        yield current()
    finally:
        for var, tok in zip(
            (trace_id_var, org_id_var, actor_var, project_id_var, task_id_var), tokens, strict=True
        ):
            var.reset(tok)  # type: ignore[attr-defined]
