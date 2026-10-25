"""Degradation levels (spec 17.3, architecture.md 4.6). Worker-owned (task common-resilience)."""

from __future__ import annotations

import uuid


def current_level(org_id: uuid.UUID | None) -> int:
    """max(Redis degrade:level, degrade:level:<org_id>), default 0; M3 also reads Nacos."""
    raise NotImplementedError("task common-resilience")


def note(level: int, reason: str) -> None:
    """Record that the current task/request ran at `level` because of `reason` (context-local accumulator);
    increments nexus_degrade_events_total."""
    raise NotImplementedError("task common-resilience")


def noted_level() -> int:
    """Highest level noted in the current context (0 if none)."""
    raise NotImplementedError("task common-resilience")


def reset() -> None:
    raise NotImplementedError("task common-resilience")
