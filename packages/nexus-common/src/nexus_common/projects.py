"""Project state machine helpers (data-model.md#projects). Worker-owned (task common-tasks).

All helpers take the org from :data:`nexus_common.context.org_id_var` (bound by Celery tasks and request
context with :func:`nexus_common.context.task_context`), because ``projects`` and
``project_status_history`` are strict org tables under RLS.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, update

from nexus_common.context import actor_var, org_id_var
from nexus_common.db import session_scope
from nexus_common.models import Project, ProjectStatusChange

ALLOWED: dict[str, set[str]] = {
    "created": {"ingesting", "failed"},
    "ingesting": {"parsing", "partial", "failed"},
    "parsing": {"extracting", "partial", "failed"},
    "extracting": {"enriching", "partial", "failed"},
    "enriching": {"graphing", "partial", "failed"},
    "graphing": {"ruling", "partial", "failed"},
    "ruling": {"reviewing", "partial", "failed"},
    "reviewing": {"ruling", "drafting", "done", "partial", "failed"},
    "drafting": {"done", "partial", "failed"},
    "done": {"ruling", "ingesting"},
    "partial": {"ingesting", "parsing", "extracting", "enriching", "graphing", "ruling", "failed"},
    "failed": set(),
}


def _require_org() -> uuid.UUID:
    org_id = org_id_var.get()
    if org_id is None:
        raise RuntimeError("nexus_common.projects needs task_context(org_id=...) around the call")
    return org_id


def transition(project_id: uuid.UUID, from_status: str, to_status: str, reason: str | None = None) -> bool:
    """Conditional UPDATE projects SET status WHERE id AND status=from_status; writes project_status_history in the
    same transaction. Returns False if the row was not in from_status. Raises ValueError for disallowed edges."""
    if to_status not in ALLOWED.get(from_status, set()):
        raise ValueError(f"illegal project transition {from_status} -> {to_status}")

    actor = actor_var.get()
    statement = update(Project).where(Project.id == project_id)
    statement = statement.where(Project.status == from_status)
    statement = statement.where(Project.is_deleted == 0)
    statement = statement.values(status=to_status, updated_by=actor)
    statement = statement.returning(Project.org_id)
    with session_scope(_require_org()) as session:
        row_org_id = session.execute(statement).scalar_one_or_none()
        if row_org_id is None:
            # Somebody else already advanced the project; never log a change that did not happen.
            return False
        session.add(
            ProjectStatusChange(
                org_id=row_org_id,
                project_id=project_id,
                from_status=from_status,
                to_status=to_status,
                reason=reason,
                created_by=actor,
            )
        )
    return True


def raise_degraded_level(project_id: uuid.UUID, level: int) -> None:
    """UPDATE projects SET degraded_level = GREATEST(degraded_level, level)."""
    level = int(level)
    if not 0 <= level <= 4:
        raise ValueError(f"degraded level must be between 0 and 4, got {level}")
    values: dict[str, Any] = {
        "degraded_level": func.greatest(Project.degraded_level, level),
        "updated_by": actor_var.get(),
    }
    statement = update(Project).where(Project.id == project_id)
    statement = statement.where(Project.is_deleted == 0)
    statement = statement.values(**values)
    with session_scope(_require_org()) as session:
        session.execute(statement)


def mark_partial_reason(project_id: uuid.UUID, reason: str) -> None:
    """Append reason to projects.status_reason (keeps last 2000 chars)."""
    # NULL || '\n' is NULL, so coalesce first: the first reason is stored without a leading newline.
    joined = func.coalesce(Project.status_reason + "\n", "") + reason
    values: dict[str, Any] = {
        "status_reason": func.right(joined, 2000),
        "updated_by": actor_var.get(),
    }
    statement = update(Project).where(Project.id == project_id)
    statement = statement.where(Project.is_deleted == 0)
    statement = statement.values(**values)
    with session_scope(_require_org()) as session:
        session.execute(statement)
