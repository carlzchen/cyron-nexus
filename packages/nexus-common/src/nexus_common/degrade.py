"""Degradation levels L0-L4 (spec 17.3, architecture.md 4.6). Worker-owned (task T58 / common-resilience).

``current_level(org_id)`` is the maximum of four sources:

* Nacos global ``degrade.level`` (manual, platform-wide)
* Nacos per-organisation ``degrade.level.<org>`` (manual, org_admin)
* Redis ``degrade:level`` / ``degrade:level:<org>`` (manual switch used before Nacos existed and still the
  fallback when Nacos is unavailable)
* breaker state (automatic): reranker/mineru -> L1, qcc_mcp -> L2, deepseek/vllm/neo4j -> L3 and both
  model providers open -> L4

Level semantics (spec 17.3):

==== ==========================================================================
L0   normal
L1   in-case Q&A uses RRF only (reranker off)
L2   registry skips Qichacha
L3   extraction uses the local vLLM; graph queries use the Postgres edge snapshot (<= 2 hops)
L4   generation features (draft narrative, Q&A) paused; **reads and rule results stay available**
==== ==========================================================================

``note(level, reason)`` accumulates context-local notes; the task/worker calls :func:`flush` at the end to
write one ``degrade_events`` row per note (trigger ``auto`` by default). ``record_event`` writes a row
immediately for Nacos-driven manual changes and fault injection.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass

import redis
from loguru import logger

from nexus_common.config import get_settings
from nexus_common.context import actor_var, org_id_var, project_id_var, task_id_var, trace_id_var
from nexus_common.observability.metrics import DEGRADE_EVENTS
from nexus_common.resilience._redis import redis_client

GLOBAL_LEVEL_KEY = "degrade:level"
ORG_LEVEL_KEY = "degrade:level:{org_id}"

#: Breaker name -> degradation level mandated by spec 17.3.
BREAKER_LEVELS: dict[str, int] = {
    "model_server": 1,
    "mineru": 1,
    "qcc_mcp": 2,
    "deepseek": 3,
    "vllm": 3,
    "neo4j": 3,
}

#: Human-readable semantics, kept in sync with ``nexus_contracts.DEGRADE_LEVELS``.
LEVEL_DESCRIPTIONS: dict[int, str] = {
    0: "normal",
    1: "qa reranker off",
    2: "registry skips qcc",
    3: "local llm for extraction / pg graph snapshot",
    4: "generation paused",
}


def clamp_level(level: int | str | None) -> int:
    """Clamp an arbitrary value to 0..4 (invalid input becomes L0)."""
    try:
        value = int(level)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0
    return max(0, min(4, value))


def describe_level(level: int) -> str:
    """Spec 17.3 description for a level."""
    return LEVEL_DESCRIPTIONS[clamp_level(level)]


# --------------------------------------------------------------------------- level features


def reranker_enabled(level: int) -> bool:
    """L1+ disables the reranker and keeps RRF only."""
    return clamp_level(level) < 1


def qcc_enabled(level: int) -> bool:
    """L2+ skips the Qichacha layer in the registry chain."""
    return clamp_level(level) < 2


def use_local_llm(level: int) -> bool:
    """L3+ routes extraction to the local vLLM."""
    return clamp_level(level) >= 3


def use_pg_graph(level: int) -> bool:
    """L3+ serves graph queries from the Postgres edge snapshot (<= 2 hops)."""
    return clamp_level(level) >= 3


def generation_paused(level: int) -> bool:
    """L4 pauses generation features (draft narrative, Q&A)."""
    return clamp_level(level) >= 4


def reads_allowed(level: int) -> bool:
    """Reading existing results and rule verdicts is never blocked, not even at L4."""
    return True


# --------------------------------------------------------------------------- context-local notes


@dataclass(frozen=True)
class Note:
    """One recorded degradation: which level, which component, why, and what triggered it."""

    level: int
    component: str
    reason: str
    trigger: str = "auto"

    def __post_init__(self) -> None:
        if self.trigger not in {"auto", "manual", "fault_injection"}:
            raise ValueError(f"unknown degrade trigger: {self.trigger!r}")


# (context key, notes) so that notes recorded in one task_context never leak into the next one.
_notes_var: ContextVar[tuple[str, tuple[Note, ...]]] = ContextVar("degrade_notes", default=("", ()))

# level, component, reason, trigger, org_id
EventWriter = Callable[[Note, uuid.UUID | None, uuid.UUID | None], None]
_event_writer: EventWriter | None = None


def set_event_writer(writer: EventWriter | None) -> None:
    """Override how degrade events are persisted (tests, or a service-owned audit sink)."""
    global _event_writer
    _event_writer = writer


def reset_event_writer() -> None:
    """Restore the default ``degrade_events`` writer."""
    set_event_writer(None)


def _context_key() -> str:
    """Identity of the current request/task; task_context() always gets a fresh trace_id/task_id."""
    return f"{trace_id_var.get()}|{task_id_var.get()}"


def _component() -> str:
    try:
        return get_settings().service_name
    except Exception:  # pragma: no cover - settings are valid in every supported environment
        return "unknown"


# --------------------------------------------------------------------------- level sources


@dataclass(frozen=True)
class LevelSource:
    """One reason why the effective level is at least ``level``."""

    level: int
    source: str
    reason: str


def _nacos_sources(org_id: uuid.UUID | None) -> list[LevelSource]:
    from nexus_common import nacos

    try:
        config = nacos.client()
        sources: list[LevelSource] = []
        global_level = clamp_level(config.get(nacos.GLOBAL_DEGRADE_KEY, 0))
        if global_level:
            sources.append(LevelSource(global_level, "nacos:global", "nacos degrade.level"))
        if org_id is not None:
            org_level = clamp_level(config.get(nacos.ORG_DEGRADE_KEY.format(org_id=org_id), 0))
            if org_level:
                sources.append(LevelSource(org_level, "nacos:org", f"nacos degrade.level.{org_id}"))
        return sources
    except Exception as exc:  # Nacos unavailable must not raise into callers
        logger.warning("degrade: nacos unavailable ({exc})", exc=type(exc).__name__)
        return []


def _redis_sources(org_id: uuid.UUID | None) -> list[LevelSource]:
    keys = [(GLOBAL_LEVEL_KEY, "redis:global")]
    if org_id is not None:
        keys.append((ORG_LEVEL_KEY.format(org_id=org_id), "redis:org"))
    try:
        values = redis_client().mget([key for key, _ in keys])
    except redis.RedisError as exc:
        logger.warning("degrade: redis unavailable while reading levels ({exc})", exc=type(exc).__name__)
        return []
    sources: list[LevelSource] = []
    for (key, source), raw in zip(keys, values, strict=True):
        if raw is None:
            continue
        try:
            level = clamp_level(int(raw))
        except (TypeError, ValueError):
            logger.warning("degrade: ignoring non-numeric level {raw!r}", raw=raw)
            continue
        if level:
            sources.append(LevelSource(level, source, f"manual level in {key}"))
    return sources


def _breaker_sources() -> list[LevelSource]:
    """Automatic levels from open breakers (state shared through Redis by pybreaker)."""
    try:
        import pybreaker

        from nexus_common import resilience
    except Exception:  # pragma: no cover - import errors are not a degradation reason
        return []
    sources: list[LevelSource] = []
    open_names: set[str] = set()
    for name, level in BREAKER_LEVELS.items():
        try:
            state = resilience.breaker(name).current_state
        except Exception as exc:  # Redis down, unknown breaker, ...
            logger.warning("degrade: cannot read breaker {name} ({exc})", name=name, exc=type(exc).__name__)
            continue
        if state == pybreaker.STATE_OPEN:
            open_names.add(name)
            sources.append(LevelSource(level, f"breaker:{name}", f"breaker {name} open"))
    if {"deepseek", "vllm"} <= open_names:
        sources.append(LevelSource(4, "breaker:models", "deepseek and vllm breakers both open"))
    return sources


def level_sources(org_id: uuid.UUID | None) -> tuple[LevelSource, ...]:
    """Every reason contributing to the effective level (including duplicate-level components)."""
    return tuple([*_nacos_sources(org_id), *_redis_sources(org_id), *_breaker_sources()])


def current_level(org_id: uuid.UUID | None) -> int:
    """max(Nacos global, Nacos org, Redis manual, automatic breakers), default 0."""
    sources = level_sources(org_id)
    return max((source.level for source in sources), default=0)


# --------------------------------------------------------------------------- event accumulation


def note(
    level: int,
    reason: str,
    *,
    component: str | None = None,
    trigger: str = "auto",
) -> None:
    """Record that the current task/request ran at ``level`` because of ``reason``.

    Notes are context-local and flushed in one batch by :func:`flush` at the end of the task. The
    ``nexus_degrade_events_total`` counter is incremented immediately (including level 0, which marks a
    fallback such as "Nacos unavailable").
    """
    key = _context_key()
    stored_key, existing = _notes_var.get()
    if stored_key != key:
        existing = ()
    entry = Note(
        level=clamp_level(level), component=component or _component(), reason=reason, trigger=trigger
    )
    _notes_var.set((key, (*existing, entry)))
    DEGRADE_EVENTS.labels(level=str(entry.level), reason=reason).inc()


def noted_level() -> int:
    """Highest level noted in the current context (0 if none)."""
    stored_key, stored_notes = _notes_var.get()
    if stored_key != _context_key():
        return 0
    return max((n.level for n in stored_notes), default=0)


def notes() -> tuple[Note, ...]:
    """Notes recorded in the current context (for writing ``degraded_level`` / reason rows at task end)."""
    stored_key, stored_notes = _notes_var.get()
    if stored_key != _context_key():
        return ()
    return stored_notes


def reset() -> None:
    """Clear context-local notes (not the persisted ``degrade_events`` rows)."""
    _notes_var.set(("", ()))


def _write_event_row(entry: Note, org_id: uuid.UUID | None, project_id: uuid.UUID | None) -> None:
    from nexus_common.db import session_scope
    from nexus_common.models import DegradeEvent

    with session_scope(org_id) as session:
        session.add(
            DegradeEvent(
                level=entry.level,
                component=entry.component,
                reason=entry.reason,
                trigger=entry.trigger,
                created_by=actor_var.get(),
                org_id=org_id,
                project_id=project_id,
            )
        )


def record_event(
    level: int,
    component: str,
    reason: str,
    trigger: str = "auto",
    *,
    org_id: uuid.UUID | None = None,
    project_id: uuid.UUID | None = None,
) -> Note:
    """Persist one ``degrade_events`` row immediately (Nacos manual change / fault injection).

    ``org_id`` defaults to the current task context; a platform event outside a task lands with
    ``org_id = NULL``. Persistence failures are logged and swallowed: a degradation must not turn into an
    outage of the caller.
    """
    entry = Note(level=clamp_level(level), component=component, reason=reason, trigger=trigger)
    DEGRADE_EVENTS.labels(level=str(entry.level), reason=reason).inc()
    if entry.level < 1:
        return entry
    writer = _event_writer or _write_event_row
    try:
        writer(
            entry,
            org_id if org_id is not None else org_id_var.get(),
            project_id if project_id is not None else project_id_var.get(),
        )
    except Exception as exc:
        logger.warning(
            "degrade: could not write event ({component}/{reason}): {exc}",
            component=component,
            reason=reason,
            exc=type(exc).__name__,
        )
    return entry


def flush(
    *,
    writer: EventWriter | None = None,
    org_id: uuid.UUID | None = None,
    project_id: uuid.UUID | None = None,
) -> int:
    """Write the accumulated notes to ``degrade_events`` once, at the end of a task.

    Returns the number of rows written and clears the context accumulator on success. Level-0 notes are
    metric-only (the table's CHECK constraint starts at L1). On a persistence failure the notes stay in the
    context so the caller can retry, and the exception never escapes.
    """
    pending = notes()
    if not pending:
        return 0
    write = writer or _event_writer or _write_event_row
    target_org = org_id if org_id is not None else org_id_var.get()
    target_project = project_id if project_id is not None else project_id_var.get()
    written = 0
    failed = False
    for entry in pending:
        if entry.level < 1:
            continue
        try:
            write(entry, target_org, target_project)
        except Exception as exc:
            failed = True
            logger.warning(
                "degrade: flush failed for {component}/{reason} ({exc})",
                component=entry.component,
                reason=entry.reason,
                exc=type(exc).__name__,
            )
        else:
            written += 1
    if not failed:
        reset()
    return written


def finish() -> int:
    """Alias for :func:`flush` used by task wrappers at the end of a Celery job."""
    return flush()
