"""Project state machine helpers (data-model.md#projects). Worker-owned (task common-tasks)."""

from __future__ import annotations

import uuid

ALLOWED: dict[str, set[str]] = {
    "created": {"ingesting", "failed"},
    "ingesting": {"parsing", "partial", "failed"},
    "parsing": {"extracting", "partial", "failed"},
    "extracting": {"enriching", "partial", "failed"},
    "enriching": {"graphing", "partial", "failed"},
    "graphing": {"ruling", "partial", "failed"},
    "ruling": {"reviewing", "partial", "failed"},
    "reviewing": {"ruling", "drafting", "done", "failed"},
    "drafting": {"done", "partial", "failed"},
    "done": {"ruling", "ingesting"},
    "partial": {"ingesting", "parsing", "extracting", "enriching", "graphing", "ruling", "failed"},
    "failed": set(),
}


def transition(project_id: uuid.UUID, from_status: str, to_status: str, reason: str | None = None) -> bool:
    """Conditional UPDATE projects SET status WHERE id AND status=from_status; writes project_status_history in the
    same transaction. Returns False if the row was not in from_status. Raises ValueError for disallowed edges."""
    raise NotImplementedError("task common-tasks")


def raise_degraded_level(project_id: uuid.UUID, level: int) -> None:
    """UPDATE projects SET degraded_level = GREATEST(degraded_level, level)."""
    raise NotImplementedError("task common-tasks")


def mark_partial_reason(project_id: uuid.UUID, reason: str) -> None:
    """Append reason to projects.status_reason (keeps last 2000 chars)."""
    raise NotImplementedError("task common-tasks")
