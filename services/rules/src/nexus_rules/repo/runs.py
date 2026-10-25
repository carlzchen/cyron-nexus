"""``rule_runs`` writes (planning/data-model.md#rule_runs).

A run is inserted with status ``running`` before the engine executes, then finished as
``succeeded`` or ``failed`` in the transaction that also writes the flags, so a crash mid-run
leaves a visible ``running`` row instead of no trace.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from nexus_common.context import actor_var
from nexus_common.db import Repository
from nexus_common.models import RuleRun


class RuleRunRepo(Repository[RuleRun]):
    model = RuleRun

    def start(
        self,
        *,
        org_id: UUID,
        project_id: UUID,
        rule_set_id: UUID,
        graph_backend: str = "neo4j",
    ) -> RuleRun:
        return self.add(
            org_id=org_id,
            project_id=project_id,
            rule_set_id=rule_set_id,
            status="running",
            graph_backend=graph_backend,
            degraded_level=0,
            coverage=[],
        )

    def finish(
        self,
        rule_run_id: UUID,
        *,
        status: str,
        graph_backend: str,
        degraded_level: int,
        coverage: list[dict[str, Any]],
    ) -> RuleRun:
        run = self.get(rule_run_id)
        if run is None:  # pragma: no cover - the row was inserted by start() in this request
            raise LookupError(f"rule_run {rule_run_id} disappeared")
        run.status = status
        run.graph_backend = graph_backend
        run.degraded_level = int(degraded_level)
        run.coverage = coverage
        run.finished_at = datetime.now(UTC)
        run.updated_by = actor_var.get()
        self.session.flush()
        return run


__all__ = ["RuleRunRepo"]
