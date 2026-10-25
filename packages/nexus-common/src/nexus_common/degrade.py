"""Degradation levels (spec 17.3, architecture.md 4.6). Worker-owned (task common-resilience)."""

from __future__ import annotations

import uuid
from contextvars import ContextVar
from dataclasses import dataclass

import redis
from loguru import logger

from nexus_common.config import get_settings
from nexus_common.context import task_id_var, trace_id_var
from nexus_common.observability.metrics import DEGRADE_EVENTS
from nexus_common.resilience._redis import redis_client

GLOBAL_LEVEL_KEY = "degrade:level"
ORG_LEVEL_KEY = "degrade:level:{org_id}"


@dataclass(frozen=True)
class Note:
    """One recorded degradation: which level, which component, why."""

    level: int
    component: str
    reason: str


# (context key, notes) so that notes recorded in one task_context never leak into the next one.
_notes_var: ContextVar[tuple[str, tuple[Note, ...]]] = ContextVar("degrade_notes", default=("", ()))


def _context_key() -> str:
    """Identity of the current request/task; task_context() always gets a fresh trace_id/task_id."""
    return f"{trace_id_var.get()}|{task_id_var.get()}"


def _component() -> str:
    try:
        return get_settings().service_name
    except Exception:  # pragma: no cover - settings are valid in every supported environment
        return "unknown"


def current_level(org_id: uuid.UUID | None) -> int:
    """max(Redis degrade:level, degrade:level:<org_id>), default 0; M3 also reads Nacos."""
    keys = [GLOBAL_LEVEL_KEY]
    if org_id is not None:
        keys.append(ORG_LEVEL_KEY.format(org_id=org_id))
    try:
        values = redis_client().mget(keys)
    except redis.RedisError:
        logger.warning("degrade: redis unavailable while reading levels; assuming normal")
        return 0
    levels: list[int] = []
    for raw in values:
        if raw is None:
            continue
        try:
            levels.append(int(raw))
        except (TypeError, ValueError):
            logger.warning("degrade: ignoring non-numeric level {raw!r}", raw=raw)
    return max(levels, default=0)


def note(level: int, reason: str) -> None:
    """Record that the current task/request ran at `level` because of `reason` (context-local accumulator);
    increments nexus_degrade_events_total."""
    key = _context_key()
    stored_key, existing = _notes_var.get()
    if stored_key != key:
        existing = ()
    _notes_var.set((key, (*existing, Note(level=int(level), component=_component(), reason=reason))))
    DEGRADE_EVENTS.labels(level=str(int(level)), reason=reason).inc()


def noted_level() -> int:
    """Highest level noted in the current context (0 if none)."""
    stored_key, stored_notes = _notes_var.get()
    if stored_key != _context_key():
        return 0
    return max((n.level for n in stored_notes), default=0)


def notes() -> tuple[Note, ...]:
    """Notes recorded in the current context (for writing `degraded_level` / reason rows at task end)."""
    stored_key, stored_notes = _notes_var.get()
    if stored_key != _context_key():
        return ()
    return stored_notes


def reset() -> None:
    _notes_var.set(("", ()))
