"""ABAC (spec 3.2, architecture.md 4.2). Single entry point for every project-scoped gateway route.
Worker-owned (task gateway-core). M1: P1, P2 (+ reviewer-list check for P4-style actions); M2 moves to OPA."""

from __future__ import annotations

from typing import Literal

from nexus_common.auth import Principal
from nexus_common.models import Project

Action = Literal["read", "create", "run", "review", "manage_members", "retry_task"]


def authorize(principal: Principal, action: Action, project: Project | None) -> None:
    """Raise NexusError('PROJECT_NOT_FOUND') when the project is invisible to the principal (wrong org, wrong
    group for analysts, soft-deleted, or None); NexusError('FORBIDDEN') when visible but the role is missing."""
    raise NotImplementedError("task gateway-core")
