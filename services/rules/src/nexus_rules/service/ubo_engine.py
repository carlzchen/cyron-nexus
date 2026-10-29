"""KYB UBO (受益所有人) computation and persistence (T57, spec 14.4 / US-18).

The graph service does the path arithmetic (each path's ratios multiplied, one person's paths
summed, cycles truncated). This module applies the ``kyb_ubo`` rule set's policy on top of that
answer:

* KYB-01: natural persons whose summed holding is ``>= 0.25`` → ``equity_25``;
* KYB-02: actual control (``control_arrangement`` / ``voting_proxy`` / ``concert_party``) even
  below 25%;
* KYB-03: when nothing was identified, fall back to senior management and mark every row
  "证件信息待客户提供" (the conclusion is incomplete by definition).

Rows are upserted into ``ubo_results`` on ``(project, entity, person, control_type)``; running the
same project twice never duplicates them.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal, Protocol
from uuid import UUID

from nexus_common.context import actor_var
from nexus_common.db import Repository
from nexus_common.errors import NexusError
from nexus_common.models import UboResult
from nexus_contracts.generated.internal import (
    GraphBackend,
    RuleCoverage,
    UboGraphResult,
    UboQuery,
)
from nexus_rules.service.loader import Rule, RuleSet
from nexus_rules.service.sets import (
    FactsPort,
    FactView,
    as_decimal,
    positions_of,
    threshold_decimal,
)

KYB_CODE = "kyb_ubo"
#: L3 degrade (spec 17.3): the graph answered from the Postgres snapshot, so only a shallow walk
#: is cheap enough and the result is explicitly labelled.
PG_SNAPSHOT_LEVEL = 3
DEGRADED_MAX_HOPS = 2
DEFAULT_MAX_HOPS = 10
FALLBACK_MISSING_NOTE = "公开数据无证件号码，证件信息待客户提供"
INCOMPLETE_MISSING_NOTE = "股权链不完整，结论为已获取数据范围内的结果"

#: ``control_arrangement.control_type`` → ``ubo_results.control_type``.
_CONTROL_TYPE_MAP = {
    "voting_proxy": "voting_proxy",
    "concert_action": "concert_action",
    "concert_party": "concert_action",
    "agreement_control": "agreement_control",
    "nominee_holding": "agreement_control",
    "other": "agreement_control",
}


class UboGraphPort(Protocol):
    """The subset of the graph HTTP port the UBO engine needs."""

    @property
    def backend(self) -> GraphBackend: ...

    def compute_ubo(self, query: UboQuery) -> UboGraphResult: ...


class ProjectView(Protocol):
    """The project facts the engine needs (ORM object or a test double)."""

    scenario: str
    issuer_entity_id: UUID | None


@dataclass(frozen=True)
class UboOwnerRow:
    """One ``ubo_results`` row, before it is persisted."""

    person_entity_id: UUID | None
    person_name: str
    ratio: Decimal
    control_type: str
    path: tuple[dict[str, Any], ...] = ()
    incomplete: bool = False
    missing_note: str | None = None

    def as_json(self) -> dict[str, Any]:
        return {
            "person_entity_id": str(self.person_entity_id) if self.person_entity_id else None,
            "person_name": self.person_name,
            "ratio": decimal_str(self.ratio),
            "control_type": self.control_type,
            "path": list(self.path),
            "incomplete": self.incomplete,
            "missing_note": self.missing_note,
        }


@dataclass(frozen=True)
class UboComputation:
    entity_id: UUID
    owners: tuple[UboOwnerRow, ...]
    incomplete: bool
    cycles_truncated: bool
    layers: dict[str, int] = field(default_factory=dict)
    degraded_level: int = 0
    coverage: tuple[RuleCoverage, ...] = ()

    def owners_json(self) -> list[dict[str, Any]]:
        return [owner.as_json() for owner in self.owners]


def decimal_str(value: Decimal) -> str:
    """Plain decimal string (no exponent, no trailing zeros): ``0.250000`` → ``0.25``."""
    return format(value.normalize(), "f")


def _backend_root(graph: Any) -> str:
    backend = getattr(graph, "backend", None)
    return str(getattr(backend, "root", backend or "neo4j"))


def graph_degraded_level(graph: Any) -> int:
    """Current degrade level of a graph port (3 = pg_snapshot)."""
    reported = getattr(graph, "degraded_level", None)
    if reported is not None:
        return int(reported)
    return PG_SNAPSHOT_LEVEL if _backend_root(graph) == "pg_snapshot" else 0


def _ubo_rule(rules: Iterable[Rule], *, control: bool | None = None, fallback: bool = False) -> Rule | None:
    for rule in rules:
        if rule.executor != "ubo":
            continue
        kinds = list(rule.params.get("control_kinds") or [])
        rule_fallback = str(rule.params.get("fallback") or "none")
        if fallback:
            if rule_fallback == "senior_management":
                return rule
            continue
        if control is True and kinds:
            return rule
        if control is False and not kinds and rule_fallback == "none":
            return rule
    return None


def _max_hops(rule: Rule | None, rule_set: RuleSet) -> int:
    raw = rule.params.get("max_hops") if rule is not None else None
    if raw is None:
        return int(threshold_decimal(rule_set.thresholds, "max_hops", str(DEFAULT_MAX_HOPS)))
    try:
        return int(raw)
    except (TypeError, ValueError):
        return DEFAULT_MAX_HOPS


def _threshold(rule: Rule | None, rule_set: RuleSet) -> Decimal:
    raw = rule.params.get("threshold") if rule is not None else None
    parsed = as_decimal(raw)
    if parsed is not None:
        return parsed
    return threshold_decimal(rule_set.thresholds, "ubo_threshold", "0.25")


def _path_signature(path: Sequence[Mapping[str, Any]]) -> tuple[str, ...] | None:
    """Identify a graph path so an accidental duplicate (cycle) is not summed twice."""
    keys: list[str] = []
    for step in path:
        edge_key = step.get("edge_key") if isinstance(step, Mapping) else None
        if edge_key is None:
            return None
        keys.append(str(edge_key))
    return tuple(keys) if keys else None


def _equity_rows(
    result: UboGraphResult, threshold: Decimal
) -> tuple[list[UboOwnerRow], list[UboOwnerRow], bool]:
    """Sum owners per ``person_entity_id`` and return (incomplete rows, all rows, incomplete)."""
    totals: dict[UUID, Decimal] = {}
    names: dict[UUID, str] = {}
    paths: dict[UUID, tuple[dict[str, Any], ...]] = {}
    seen: set[tuple[UUID, tuple[str, ...] | None]] = set()
    incomplete = bool(result.incomplete)

    for owner in result.owners:
        incomplete = incomplete or bool(owner.incomplete)
        person = owner.person_entity_id
        if person is None:
            continue
        signature = _path_signature(owner.path)
        if signature is not None and (person, signature) in seen:
            continue
        if signature is not None:
            seen.add((person, signature))
        ratio = as_decimal(owner.ratio)
        if ratio is None:
            continue
        totals[person] = totals.get(person, Decimal(0)) + ratio
        names.setdefault(person, owner.person_name)
        paths.setdefault(person, tuple(dict(step) for step in owner.path))

    rows: list[UboOwnerRow] = []
    for person, ratio in totals.items():
        if ratio < threshold:
            continue
        rows.append(
            UboOwnerRow(
                person_entity_id=person,
                person_name=names.get(person, str(person)),
                ratio=ratio,
                control_type="equity_25",
                path=paths.get(person, ()),
                incomplete=incomplete,
                missing_note=INCOMPLETE_MISSING_NOTE if incomplete else None,
            )
        )
    rows.sort(key=lambda row: (-row.ratio, str(row.person_entity_id), row.person_name))
    all_rows = [
        UboOwnerRow(
            person_entity_id=person,
            person_name=names.get(person, str(person)),
            ratio=ratio,
            control_type="equity_25",
            path=paths.get(person, ()),
            incomplete=incomplete,
            missing_note=INCOMPLETE_MISSING_NOTE if incomplete else None,
        )
        for person, ratio in totals.items()
    ]
    return rows, all_rows, incomplete


def _control_entries(fact: FactView, kind: str, group: frozenset[UUID]) -> list[tuple[UUID, str, str]]:
    payload = fact.payload
    if kind == "control_arrangement":
        if fact.subject_id in group:
            person = fact.object_id
        else:
            person = fact.subject_id
        if person is None or person in group:
            return []
        raw_type = str(payload.get("control_type") or "")
        control_type = _CONTROL_TYPE_MAP.get(raw_type, "agreement_control")
        name = str(payload.get("controller_name") or payload.get("person_name") or person)
        return [(person, control_type, name)]
    if kind == "voting_proxy":
        person = fact.object_id if fact.object_id not in group else fact.subject_id
        if person is None or person in group:
            return []
        name = str(payload.get("proxy_name") or payload.get("person_name") or person)
        return [(person, "voting_proxy", name)]
    if kind == "concert_party":
        parties = payload.get("parties")
        party_name = ""
        if isinstance(parties, list) and parties:
            party_name = str(parties[0])
        out: list[tuple[UUID, str, str]] = []
        for person in (fact.subject_id, fact.object_id):
            if person is None or person in group:
                continue
            name = str(payload.get("person_name") or party_name or person)
            out.append((person, "concert_action", name))
        return out
    return []


def _control_rows(
    facts: FactsPort,
    kinds: Iterable[str],
    group: frozenset[UUID],
    ratios: Mapping[UUID, Decimal],
    incomplete: bool,
) -> list[UboOwnerRow]:
    seen: set[tuple[UUID, str]] = set()
    rows: list[UboOwnerRow] = []
    for kind in kinds:
        for fact in facts.facts(kind):
            if not fact.verified:
                continue
            for person, control_type, name in _control_entries(fact, kind, group):
                key = (person, control_type)
                if key in seen:
                    continue
                seen.add(key)
                rows.append(
                    UboOwnerRow(
                        person_entity_id=person,
                        person_name=name,
                        ratio=ratios.get(person, Decimal(0)),
                        control_type=control_type,
                        path=(),
                        incomplete=incomplete,
                        missing_note=INCOMPLETE_MISSING_NOTE if incomplete else None,
                    )
                )
    rows.sort(key=lambda row: (row.control_type, str(row.person_entity_id), row.person_name))
    return rows


def _officer_entries(fact: FactView, group: frozenset[UUID]) -> tuple[UUID | None, str] | None:
    if fact.subject_id in group and fact.object_id is not None:
        person = fact.object_id
    elif fact.object_id in group and fact.subject_id is not None:
        person = fact.subject_id
    else:
        return None
    name = str(fact.payload.get("person_name") or person)
    return person, name


def _fallback_rows(facts: FactsPort, group: frozenset[UUID]) -> list[UboOwnerRow]:
    allowed = {"chairman", "ceo", "cfo", "director"}
    rows: list[UboOwnerRow] = []
    seen: set[UUID | None] = set()
    for fact in facts.facts("officer"):
        if not fact.verified:
            continue
        entry = _officer_entries(fact, group)
        if entry is None:
            continue
        person, name = entry
        if person in seen or not (positions_of(fact) & allowed):
            continue
        seen.add(person)
        rows.append(
            UboOwnerRow(
                person_entity_id=person,
                person_name=name,
                ratio=Decimal(0),
                control_type="senior_management_fallback",
                path=(),
                incomplete=True,
                missing_note=FALLBACK_MISSING_NOTE,
            )
        )
    rows.sort(key=lambda row: (str(row.person_entity_id), row.person_name))
    return rows


def _coverage(
    rule: Rule, rows: Sequence[UboOwnerRow], layers: Mapping[str, int], *, has_data: bool
) -> RuleCoverage:
    """Build one rule's coverage from whether its inputs existed at all.

    An empty owner list means two very different things: the ownership chain was read and nobody
    reached the threshold (a real no-hit), or the chain was never available (e.g. the Tianyancha
    free plan gates shareholder data and the graph therefore has zero ownership edges). Only the
    caller knows which one happened, so ``has_data`` is explicit here: reporting the second case as
    ``targets_with_data=1, data_insufficient=0`` would present "no data" as a clean check and
    contradict the empty/incomplete UBO projection (T105).
    """
    return RuleCoverage(
        rule_id=rule.id,
        title=rule.title,
        targets=1,
        targets_with_data=1 if has_data else 0,
        hits=len(rows),
        data_insufficient=0 if has_data else 1,
        layers=dict(layers),
    )


def compute(
    project: ProjectView,
    entity: UUID,
    rule_set: RuleSet,
    *,
    facts: FactsPort,
    graph: UboGraphPort,
    rule_ids: Iterable[str] | None = None,
) -> UboComputation:
    """Compute the UBO list for ``entity`` under the ``kyb_ubo`` rule set.

    Only KYB (``project.scenario == 'kyb'``) projects are allowed; anything else is a 422
    ``VALIDATION_ERROR`` (contract ``POST /internal/rules/ubo``).
    """
    if project.scenario != "kyb":
        raise NexusError("VALIDATION_ERROR", "ubo requires a kyb project")
    if rule_set.code != KYB_CODE:
        raise NexusError("VALIDATION_ERROR", f"ubo requires the {KYB_CODE} rule set")

    selected = set(rule_ids) if rule_ids is not None else None
    ubo_rules = [rule for rule in rule_set.rules if rule.executor == "ubo"]
    equity_rule = _ubo_rule(ubo_rules, control=False)
    control_rule = _ubo_rule(ubo_rules, control=True)
    fallback_rule = _ubo_rule(ubo_rules, fallback=True)

    threshold = _threshold(equity_rule, rule_set)
    max_hops = _max_hops(equity_rule, rule_set)
    control_kinds = list(control_rule.params.get("control_kinds") or []) if control_rule else []
    treat_cycle_as: Literal["approximate", "truncate"] = (
        "truncate"
        if str((equity_rule.params.get("treat_cycle_as") if equity_rule else "") or "") == "truncate"
        else "approximate"
    )

    degraded_before = graph_degraded_level(graph) >= PG_SNAPSHOT_LEVEL
    effective_hops = DEGRADED_MAX_HOPS if degraded_before and max_hops > DEGRADED_MAX_HOPS else max_hops
    query = UboQuery(
        root_entity_id=entity,
        threshold=decimal_str(threshold),
        max_hops=effective_hops,
        treat_cycle_as=treat_cycle_as,
    )
    result = graph.compute_ubo(query)

    degraded_after = graph_degraded_level(graph) >= PG_SNAPSHOT_LEVEL
    if degraded_after and effective_hops > DEGRADED_MAX_HOPS:
        effective_hops = DEGRADED_MAX_HOPS
        result = graph.compute_ubo(
            UboQuery(
                root_entity_id=entity,
                threshold=decimal_str(threshold),
                max_hops=effective_hops,
                treat_cycle_as=treat_cycle_as,
            )
        )
    degraded_level = PG_SNAPSHOT_LEVEL if degraded_after else 0

    equity_rows, all_equity_rows, equity_incomplete = _equity_rows(result, threshold)
    # ``layers`` counts the ownership edges the graph actually walked, so a non-empty mapping (or any
    # person found below the threshold) proves the chain was available. Empty means we never had
    # shareholder data, which is different from "read it and found nobody at/above 25%".
    equity_has_data = bool(result.layers) or bool(all_equity_rows)
    incomplete = equity_incomplete
    ratios = {row.person_entity_id: row.ratio for row in all_equity_rows if row.person_entity_id}
    group = frozenset(entity_id for entity_id in (entity, project.issuer_entity_id) if entity_id is not None)

    control_rows = _control_rows(facts, control_kinds, group, ratios, incomplete)
    # Measure control evidence before the dedupe below: a controller who is already listed under
    # KYB-01 still proves that control data existed.
    control_has_data = bool(control_rows)
    # A person already listed under KYB-01 does not need a second "actual control" row.
    identities = {row.person_entity_id for row in equity_rows if row.person_entity_id is not None}
    control_rows = [row for row in control_rows if row.person_entity_id not in identities]

    rows: list[UboOwnerRow] = []
    coverage: list[RuleCoverage] = []
    if equity_rule is not None and (selected is None or equity_rule.id in selected):
        rows.extend(equity_rows)
        coverage.append(_coverage(equity_rule, equity_rows, result.layers, has_data=equity_has_data))
    if control_rule is not None and (selected is None or control_rule.id in selected):
        rows.extend(control_rows)
        coverage.append(_coverage(control_rule, control_rows, result.layers, has_data=control_has_data))

    if not rows and fallback_rule is not None and (selected is None or fallback_rule.id in selected):
        fallback_rows = _fallback_rows(facts, group)
        rows.extend(fallback_rows)
        incomplete = True
        coverage.append(_coverage(fallback_rule, fallback_rows, result.layers, has_data=bool(fallback_rows)))

    return UboComputation(
        entity_id=entity,
        owners=tuple(rows),
        incomplete=incomplete,
        cycles_truncated=bool(result.cycles_truncated),
        layers=dict(result.layers),
        degraded_level=degraded_level,
        coverage=tuple(coverage),
    )


class UboResultRepo(Repository[UboResult]):
    """``ubo_results`` upsert (partial unique index on project/entity/person/control_type)."""

    model = UboResult

    def live(self, project_id: UUID, entity_id: UUID) -> list[UboResult]:
        return self.list(UboResult.project_id == project_id, UboResult.entity_id == entity_id)

    def sync(
        self,
        *,
        org_id: UUID,
        project_id: UUID,
        entity_id: UUID,
        rule_run_id: UUID,
        owners: Sequence[UboOwnerRow],
    ) -> list[UboResult]:
        existing = {(row.person_entity_id, row.control_type): row for row in self.live(project_id, entity_id)}
        seen: set[tuple[UUID | None, str]] = set()
        written: list[UboResult] = []
        for owner in owners:
            key = (owner.person_entity_id, owner.control_type)
            if key in seen:  # the caller already deduped; keep the DB invariant explicit
                continue
            seen.add(key)
            values: dict[str, Any] = {
                "person_name": owner.person_name,
                "ratio": owner.ratio,
                "path": list(owner.path),
                "incomplete": owner.incomplete,
                "missing_note": owner.missing_note,
                "rule_run_id": rule_run_id,
            }
            row = existing.get(key)
            if row is None:
                written.append(
                    self.add(
                        org_id=org_id,
                        project_id=project_id,
                        entity_id=entity_id,
                        person_entity_id=owner.person_entity_id,
                        control_type=owner.control_type,
                        **values,
                    )
                )
                continue
            for field_name, value in values.items():
                setattr(row, field_name, value)
            row.updated_by = actor_var.get()
            self.session.flush()
            written.append(row)

        for key, row in existing.items():
            if key not in seen:
                self.soft_delete(row.id)
        return written


__all__ = [
    "DEGRADED_MAX_HOPS",
    "FALLBACK_MISSING_NOTE",
    "KYB_CODE",
    "PG_SNAPSHOT_LEVEL",
    "UboComputation",
    "UboGraphPort",
    "UboOwnerRow",
    "UboResultRepo",
    "compute",
    "decimal_str",
    "graph_degraded_level",
]
