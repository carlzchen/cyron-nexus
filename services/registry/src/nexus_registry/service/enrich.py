"""registry.enrich_project: enrich only US-05 candidates for a project (contracts/tasks.yaml)."""

from __future__ import annotations

import uuid
from typing import Any

from loguru import logger

from nexus_common import degrade
from nexus_common.context import task_context
from nexus_common.db import Repository, session_scope
from nexus_common.errors import NexusError
from nexus_common.models import Project
from nexus_registry.service.candidates import candidate_entity_ids
from nexus_registry.service.lookup import lookup
from nexus_registry.service.store import load_entity
from nexus_registry.service.types import FactKind

DEFAULT_FACT_KINDS: tuple[FactKind, ...] = ("basic", "shareholder", "officer")


class _ProjectRepository(Repository[Project]):
    model = Project


def enrich_project(
    *, org_id: uuid.UUID, actor: str, project_id: uuid.UUID, run_no: int, trace_id: str
) -> dict[str, Any]:
    """Look up every eligible candidate entity of the project and persist the registry facts."""
    with task_context(org_id, actor, trace_id, project_id, task_id=f"{project_id}:enrich:{run_no}"):
        with session_scope(org_id) as session:
            project = _ProjectRepository(session).get(project_id)
            if project is None:
                raise NexusError("PROJECT_NOT_FOUND", "project is not visible to this organisation")
            if project.scenario == "kyb":
                from nexus_registry.service.kyb_discovery import enrich_kyb

                # Leave this read transaction before network calls and writes.
                is_kyb = True
            else:
                is_kyb = False
            issuer_id = project.issuer_entity_id
            if is_kyb:
                candidates: list[uuid.UUID] = []
            elif issuer_id is None:
                logger.warning(
                    "registry: project {project} has no issuer entity; nothing to enrich",
                    project=str(project_id),
                )
                candidates = []
            else:
                issuer = load_entity(session, issuer_id)
                candidates = (
                    []
                    if issuer is None
                    else candidate_entity_ids(session, project_id=project_id, issuer=issuer)
                )

        if is_kyb:
            from nexus_registry.service.kyb_budget import kyb_budget

            with kyb_budget(org_id, project_id, run_no) as budget:
                result = enrich_kyb(org_id=org_id, actor=actor, project_id=project_id)
                if budget.exhausted:
                    result["kyb_incomplete"] = True
                    result["kyb_reason"] = "provider call budget exhausted or unavailable"
                return result

        looked_up = 0
        facts_written = 0
        skipped: dict[str, int] = {}
        for entity_id in candidates:
            result = lookup(
                entity_id=entity_id,
                fact_kinds=DEFAULT_FACT_KINDS,
                org_id=org_id,
                actor=actor,
                project_id=project_id,
            )
            looked_up += 1
            facts_written += sum(1 for item in result.results if not item.from_cache)
            for item in result.skipped:
                name = item.provider.root
                skipped[name] = skipped.get(name, 0) + 1

        return {
            "candidates": len(candidates),
            "looked_up": looked_up,
            "facts_written": facts_written,
            "skipped": skipped,
            "degraded_level": degrade.noted_level(),
        }
