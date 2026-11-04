"""/internal/rules/ubo (contracts/internal.yaml: rulesComputeUbo).

Runs the ``kyb_ubo`` rule set synchronously for one KYB project, writes ``ubo_results`` (unless
``persist=false``) and records a ``rule_runs`` row whose ``coverage`` carries the graph data layers.
The graph service owns the path arithmetic; ``nexus_rules.service.ubo_engine`` owns KYB policy.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Any
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends
from loguru import logger
from sqlalchemy import select

from nexus_common.auth import Principal, encode_principal_header, internal_principal
from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_common.http import client, outbound_principal
from nexus_common.models import Project, RuleRun
from nexus_contracts.generated.internal import (
    GraphBackend,
    UboGraphResult,
    UboQuery,
    UboRunRequest,
    UboRunResult,
)
from nexus_rules.adapters import PostgresFactsPort
from nexus_rules.repo import ProjectRepo, RuleRunRepo, RuleSetRepo
from nexus_rules.service import RuleSet, load_ruleset
from nexus_rules.service.ubo_engine import KYB_CODE, UboResultRepo, compute

router = APIRouter(tags=["rules"])

UBO_PATH = "/internal/graph/projects/{project_id}/ubo"


@dataclass(frozen=True)
class _ProjectView:
    scenario: str
    issuer_entity_id: UUID | None


class HttpUboGraphPort:
    """``UboGraphPort`` over ``POST /internal/graph/projects/{id}/ubo``.

    ``UboGraphResult`` has no ``backend`` member in the contract (unlike paths/neighbors), so the
    adapter accepts it when the graph service sends it anyway; absent that it stays ``neo4j``.
    """

    def __init__(self, project_id: UUID, http: httpx.Client) -> None:
        self._project_id = project_id
        self._http = http
        self._backend: GraphBackend = GraphBackend.model_validate("neo4j")

    @property
    def backend(self) -> GraphBackend:
        return self._backend

    @property
    def degraded_level(self) -> int:
        return 3 if self._backend.root == "pg_snapshot" else 0

    def compute_ubo(self, query: UboQuery) -> UboGraphResult:
        response = self._http.post(
            UBO_PATH.format(project_id=self._project_id),
            json=query.model_dump(mode="json"),
        )
        response.raise_for_status()
        raw: dict[str, Any] = response.json()
        backend = raw.get("backend")
        if backend in {"neo4j", "pg_snapshot"}:
            self._backend = GraphBackend.model_validate(backend)
        return UboGraphResult.model_validate(raw)


def _selected_rule_ids(rule_set: RuleSet, requested: list[str] | None) -> list[str] | None:
    if requested is None:
        return None
    selected = list(dict.fromkeys(requested))
    known = {rule.id for rule in rule_set.rules}
    unknown = [rule_id for rule_id in selected if rule_id not in known]
    if unknown:
        raise NexusError("VALIDATION_ERROR", f"unknown rule ids: {', '.join(unknown)}")
    return selected


@router.post("/internal/rules/ubo", response_model=UboRunResult)
def compute_ubo(
    body: UboRunRequest,
    principal: Annotated[Principal, Depends(internal_principal)],
) -> UboRunResult:
    with session_scope(principal.org_id) as session:
        project = ProjectRepo(session).require(body.project_id)
        if project.scenario != "kyb":
            raise NexusError("VALIDATION_ERROR", "ubo requires a kyb project")
        entity_id = body.entity_id or project.issuer_entity_id
        if entity_id is None:
            raise NexusError("VALIDATION_ERROR", "project has no issuer entity; run entity resolution first")
        project_view = _ProjectView(
            scenario=project.scenario,
            issuer_entity_id=project.issuer_entity_id,
        )
        rule_set_row = RuleSetRepo(session).active_by_code(KYB_CODE)
        if rule_set_row is None:
            raise NexusError("VALIDATION_ERROR", f"no active rule set for {KYB_CODE}")
        rule_set_id = rule_set_row.id
        definition = rule_set_row.definition

    rule_set = load_ruleset(definition)
    selected = _selected_rule_ids(rule_set, body.rule_ids)

    with session_scope(principal.org_id) as session:
        locked_project = session.execute(
            select(Project).where(Project.id == body.project_id, Project.is_deleted == 0).with_for_update()
        ).scalar_one()
        if body.entity_id is None and locked_project.issuer_entity_id != entity_id:
            raise NexusError("RULES_RERUNNING", "project subject changed during UBO preparation")
        run = RuleRunRepo(session).start(
            org_id=principal.org_id,
            project_id=body.project_id,
            rule_set_id=rule_set_id,
        )
        run.ubo_entity_id = entity_id
        if body.persist is not False:
            locked_project.ubo_revision += 1
            run.ubo_revision = locked_project.ubo_revision
        session.flush()
        rule_run_id = run.id
        revision = run.ubo_revision

    graph: HttpUboGraphPort | None = None
    try:
        with client("graph") as http:
            graph = HttpUboGraphPort(body.project_id, http)
            with outbound_principal(lambda: encode_principal_header(principal)):
                result = compute(
                    project_view,
                    entity_id,
                    rule_set,
                    facts=PostgresFactsPort(principal.org_id, body.project_id),
                    graph=graph,
                    rule_ids=selected,
                )
                degraded_level = result.degraded_level
                backend_root = graph.backend.root
                with session_scope(principal.org_id) as session:
                    locked_project = session.execute(
                        select(Project)
                        .where(Project.id == body.project_id, Project.is_deleted == 0)
                        .with_for_update()
                    ).scalar_one()
                    if revision is not None and locked_project.ubo_revision != revision:
                        raise NexusError("RULES_RERUNNING", "a newer UBO computation superseded this run")
                    run_row = session.get(RuleRun, rule_run_id)
                    assert run_row is not None
                    run_row.ubo_incomplete = result.incomplete
                    run_row.ubo_cycles_truncated = result.cycles_truncated
                    run_row.ubo_layers = dict(result.layers)
                    if revision is not None and result.incomplete:
                        locked_project.completeness = "incomplete"
                    if body.persist is not False:
                        UboResultRepo(session).sync(
                            org_id=principal.org_id,
                            project_id=body.project_id,
                            entity_id=entity_id,
                            rule_run_id=rule_run_id,
                            owners=result.owners,
                        )
                    RuleRunRepo(session).finish(
                        rule_run_id,
                        status="succeeded",
                        graph_backend=backend_root,
                        degraded_level=degraded_level,
                        coverage=[item.model_dump(mode="json") for item in result.coverage],
                    )
    except Exception as exc:
        logger.warning("ubo run {} failed: {}: {}", rule_run_id, type(exc).__name__, exc)
        backend_root = graph.backend.root if graph is not None else "neo4j"
        degraded_level = graph.degraded_level if graph is not None else 0
        with session_scope(principal.org_id) as session:
            RuleRunRepo(session).finish(
                rule_run_id,
                status="failed",
                graph_backend=backend_root,
                degraded_level=degraded_level,
                coverage=[],
            )
        if isinstance(exc, NexusError) and exc.code == "RULES_RERUNNING":
            raise
        raise NexusError("UPSTREAM_UNAVAILABLE", f"{type(exc).__name__}: {exc}") from exc

    assert graph is not None  # the try block assigns it before any result is produced
    return UboRunResult(
        project_id=body.project_id,
        entity_id=entity_id,
        rule_run_id=rule_run_id,
        owners=result.owners_json(),
        incomplete=result.incomplete,
        cycles_truncated=result.cycles_truncated,
        degraded_level=degraded_level,
    )


__all__ = ["HttpUboGraphPort", "router"]
