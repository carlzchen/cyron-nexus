"""/internal/rules/runs. Contract: contracts/internal.yaml.

Synchronously runs a rule set for one project:

1. validate the project (RLS: another org's project is ``PROJECT_NOT_FOUND``) and load the active
   rule set from ``rule_sets.definition``;
2. insert ``rule_runs`` with status ``running``;
3. run the deterministic engine against the Postgres facts port and the graph HTTP port;
4. in one transaction, upsert / retire ``flags`` and finish the ``rule_runs`` row with ``coverage``.

A failing graph call produces a ``200`` with ``status=failed`` and ``errors`` (contract
``RuleRunResult``), not a 5xx: the caller (agent) records the degraded step and continues.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends
from loguru import logger

from nexus_common import degrade
from nexus_common.auth import Principal, encode_principal_header, internal_principal
from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_common.http import client, outbound_principal
from nexus_contracts.generated.internal import (
    Counts,
    Error,
    GraphBackend,
    RuleRunRequest,
    RuleRunResult,
)
from nexus_rules.adapters import HttpGraphPort, PostgresFactsPort
from nexus_rules.repo import FlagRepo, ProjectRepo, RuleRunRepo, RuleSetRepo
from nexus_rules.service import RuleSet, load_ruleset, run_ruleset

router = APIRouter(tags=["rules"])

#: Returned in ``errors[].rule_id`` when the failure is not attributable to a single rule
#: (e.g. the graph is down while computing entity sets).
ALL_RULES = "*"


def _selected_rule_ids(rule_set: RuleSet, requested: list[str] | None) -> list[str] | None:
    if requested is None:
        return None
    selected = list(dict.fromkeys(requested))
    known = {rule.id for rule in rule_set.rules}
    unknown = [rule_id for rule_id in selected if rule_id not in known]
    if unknown:
        raise NexusError("VALIDATION_ERROR", f"unknown rule ids: {', '.join(unknown)}")
    return selected


def _failed_rule_id(rule_set: RuleSet, selected: list[str] | None) -> str:
    if selected:
        return selected[0]
    return rule_set.rules[0].id if rule_set.rules else ALL_RULES


def _counts(
    *,
    hit: int = 0,
    data_insufficient: int = 0,
    created: int = 0,
    updated: int = 0,
    retired: int = 0,
) -> Counts:
    return Counts(
        hit=hit,
        data_insufficient=data_insufficient,
        created=created,
        updated=updated,
        retired=retired,
    )


@router.post("/internal/rules/runs", response_model=RuleRunResult)
def run_rules(
    body: RuleRunRequest,
    principal: Annotated[Principal, Depends(internal_principal)],
) -> RuleRunResult:
    with session_scope(principal.org_id) as session:
        ProjectRepo(session).require(body.project_id)
        rule_set_row = RuleSetRepo(session).active_by_code(body.rule_set_code)
        if rule_set_row is None:
            raise NexusError("VALIDATION_ERROR", f"no active rule set for {body.rule_set_code}")
        rule_set_id = rule_set_row.id
        definition = rule_set_row.definition

    rule_set = load_ruleset(definition)
    selected = _selected_rule_ids(rule_set, body.rule_ids)

    with session_scope(principal.org_id) as session:
        rule_run_id = (
            RuleRunRepo(session)
            .start(
                org_id=principal.org_id,
                project_id=body.project_id,
                rule_set_id=rule_set_id,
            )
            .id
        )

    graph: HttpGraphPort | None = None
    try:
        with client("graph") as http:
            graph = HttpGraphPort(body.project_id, http)
            with outbound_principal(lambda: encode_principal_header(principal)):
                result = run_ruleset(
                    rule_set,
                    PostgresFactsPort(principal.org_id, body.project_id),
                    graph,
                    None,
                    rule_ids=selected,
                )
                backend_root = graph.backend.root
                degraded_level = degrade.noted_level()
                coverage = [item.model_dump(mode="json") for item in result.coverage]
                with session_scope(principal.org_id) as session:
                    flags = FlagRepo(session).apply(
                        org_id=principal.org_id,
                        project_id=body.project_id,
                        rule_run_id=rule_run_id,
                        rule_set=rule_set,
                        result=result,
                        degraded_level=degraded_level,
                    )
                    RuleRunRepo(session).finish(
                        rule_run_id,
                        status="succeeded",
                        graph_backend=backend_root,
                        degraded_level=degraded_level,
                        coverage=coverage,
                    )
    except Exception as exc:
        logger.warning("rule run {} failed: {}: {}", rule_run_id, type(exc).__name__, exc)
        backend_root = graph.backend.root if graph is not None else "neo4j"
        degraded_level = degrade.noted_level()
        with session_scope(principal.org_id) as session:
            RuleRunRepo(session).finish(
                rule_run_id,
                status="failed",
                graph_backend=backend_root,
                degraded_level=degraded_level,
                coverage=[],
            )
        return RuleRunResult(
            rule_run_id=rule_run_id,
            status="failed",
            backend=GraphBackend.model_validate(backend_root),
            degraded_level=degraded_level,
            counts=_counts(),
            coverage=[],
            errors=[
                Error(
                    rule_id=_failed_rule_id(rule_set, selected),
                    message=f"{type(exc).__name__}: {exc}",
                )
            ],
        )

    assert graph is not None  # the try block assigns it before any result is produced
    return RuleRunResult(
        rule_run_id=rule_run_id,
        status="succeeded",
        backend=graph.backend,
        degraded_level=degraded_level,
        counts=_counts(
            hit=len(result.hits),
            data_insufficient=len(result.insufficient),
            created=flags.created,
            updated=flags.updated,
            retired=flags.retired,
        ),
        coverage=result.coverage,
    )


__all__ = ["router"]
