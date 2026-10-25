"""Rule engine orchestration: requirements, execution order, dedupe and coverage (T12)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

from nexus_contracts.generated.internal import RuleCoverage
from nexus_rules.service.executors import ExecContext, Hit, execute
from nexus_rules.service.loader import Rule, RuleSet, merge_thresholds
from nexus_rules.service.sets import (
    EntitySets,
    FactIndex,
    FactsPort,
    FactView,
    GraphPort,
    compute_entity_sets,
)

_MISSING_NAMES = {
    "shareholder": "股东数据",
    "officer": "董监高数据",
    "subsidiary": "子公司数据",
    "disclosed_related_party": "已披露关联方数据",
    "top_customer": "前五大客户数据",
    "top_supplier": "前五大供应商数据",
    "concert_party": "一致行动人数据",
    "trust_or_platform": "信托或持股平台数据",
    "voting_proxy": "表决权委托数据",
    "related_transaction": "关联交易数据",
    "counterparty_side_data": "交易对手方的股权与任职数据",
    "bank_transactions": "银行流水数据",
}


@dataclass(frozen=True)
class Insufficient:
    """A ``data_insufficient`` flag (README#data_insufficient 红旗)."""

    rule_id: str
    title: str
    missing_requirements: tuple[str, ...]
    explanation: str
    severity: str = "info"

    @property
    def dedupe_key(self) -> str:
        return f"{self.rule_id}:-:-"


@dataclass(frozen=True)
class EngineResult:
    hits: list[Hit]
    insufficient: list[Insufficient]
    coverage: list[RuleCoverage]


def _missing_labels(requirements: Iterable[str]) -> str:
    labels: list[str] = []
    for requirement in requirements:
        if requirement.startswith("registry:"):
            labels.append(f"工商数据（{requirement.split(':', 1)[1]}）")
        else:
            labels.append(_MISSING_NAMES.get(requirement, requirement))
    return "、".join(labels)


def _insufficient(rule: Rule, missing: Iterable[str]) -> Insufficient:
    requirements = tuple(missing)
    return Insufficient(
        rule_id=rule.id,
        title=rule.title,
        missing_requirements=requirements,
        explanation=f"数据不足，无法判定：缺少 {_missing_labels(requirements)}",
    )


def _pair_key(subject: UUID, obj: UUID) -> frozenset[UUID]:
    return frozenset({subject, obj})


def _empty_coverage(rule: Rule, data_insufficient: int = 0) -> RuleCoverage:
    return RuleCoverage(
        rule_id=rule.id,
        title=rule.title,
        targets=0,
        targets_with_data=0,
        hits=0,
        data_insufficient=data_insufficient,
        layers={},
    )


def run_ruleset(
    rule_set: RuleSet,
    facts: FactsPort,
    graph: GraphPort,
    thresholds: Mapping[str, Decimal | str] | None = None,
    *,
    rule_ids: Iterable[str] | None = None,
) -> EngineResult:
    """Run a rule set in YAML order and return hits, data_insufficient flags and coverage.

    ``rule_ids`` is an optional subset (the service's ``RuleRunRequest.rule_ids``). Cross-rule
    dedupe (``exclude_if_hit_by``) only sees rules that actually ran, matching README#跨规则去重.
    """
    merged = merge_thresholds(rule_set, thresholds)
    index = FactIndex(facts)
    issuer = facts.issuer_entity_id()
    sets = compute_entity_sets(index, graph, issuer, merged)
    ctx = ExecContext(index=index, graph=graph, sets=sets, issuer=issuer, thresholds=merged)

    selected = set(rule_ids) if rule_ids is not None else None
    hits: list[Hit] = []
    insufficient: list[Insufficient] = []
    coverage: list[RuleCoverage] = []
    hits_by_rule: dict[str, set[frozenset[UUID]]] = {}

    for rule in rule_set.rules:
        if selected is not None and rule.id not in selected:
            continue

        # allow_empty: a missing kind means "确实没有" (e.g. no concert parties), so the rule is
        # simply not hit and no data_insufficient flag is produced.
        if any(not index.has_verified(kind) for kind in rule.allow_empty):
            coverage.append(_empty_coverage(rule))
            continue

        missing_all = [kind for kind in rule.requires_all if not index.has_verified(kind)]
        missing_any: list[str] = []
        if rule.requires_any and not any(index.has_verified(kind) for kind in rule.requires_any):
            missing_any = list(rule.requires_any)
        missing = missing_all + missing_any
        if missing:
            insufficient.append(_insufficient(rule, missing))
            coverage.append(_empty_coverage(rule, data_insufficient=1))
            continue

        outcome = execute(rule, ctx)

        excluded_pairs: set[frozenset[UUID]] = set()
        for other_rule_id in rule.params.get("exclude_if_hit_by", []) or []:
            excluded_pairs |= hits_by_rule.get(str(other_rule_id), set())

        emitted: list[Hit] = []
        emitted_pairs: set[frozenset[UUID]] = set()
        for hit in outcome.hits:
            key = _pair_key(hit.subject.id, hit.object.id)
            if key in excluded_pairs or key in emitted_pairs:
                continue
            emitted_pairs.add(key)
            emitted.append(hit)

        if emitted:
            hits_by_rule.setdefault(rule.id, set()).update(emitted_pairs)
        hits.extend(emitted)

        if outcome.targets > 0 and outcome.data_insufficient == outcome.targets:
            insufficient.append(_insufficient(rule, ["counterparty_side_data"]))

        coverage.append(
            RuleCoverage(
                rule_id=rule.id,
                title=rule.title,
                targets=outcome.targets,
                targets_with_data=outcome.targets_with_data,
                hits=len(emitted),
                data_insufficient=outcome.data_insufficient,
                layers=dict(outcome.layers),
            )
        )

    return EngineResult(hits=hits, insufficient=insufficient, coverage=coverage)


__all__ = [
    "EngineResult",
    "EntitySets",
    "FactView",
    "Insufficient",
    "Rule",
    "RuleCoverage",
    "RuleSet",
    "run_ruleset",
]
