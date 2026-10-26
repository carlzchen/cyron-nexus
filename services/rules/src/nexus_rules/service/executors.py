"""Rule executors: path, pairwise_path, fact_filter, overlap, officer_concurrent_post.

Semantics are defined in ``services/rules/README.md#executor``. Each executor is pure and only
talks to the ``GraphPort`` / ``FactsPort`` views; the engine owns requirement checks, cross-rule
dedupe and coverage aggregation.
"""

from __future__ import annotations

import statistics
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from itertools import combinations
from typing import Any, Literal
from uuid import UUID

from nexus_contracts.generated.internal import (
    EntityKind,
    EntityRef,
    FoundPath,
    GraphEdge,
    GraphNode,
    PathStep,
    UboQuery,
)
from nexus_rules.service.loader import Rule
from nexus_rules.service.sets import (
    DATA_REL_TYPES,
    WEAK_REL_TYPES,
    BankTxnView,
    EntitySets,
    FactIndex,
    FactView,
    GraphPort,
    RegistryFactView,
    as_date,
    as_decimal,
    counterparty_id,
    find_paths,
    months_before,
    neighbor_result,
    positions_of,
    provider_of,
    ratio_of,
    rel_type_of,
    tenure_overlaps,
    threshold_decimal,
    working_days_between,
)

OFFICE_REL_TYPES = ("DIRECTOR_OF", "EXECUTIVE_OF", "LEGAL_REP_OF", "SUPERVISOR_OF")

_VEHICLE_TYPE_CN = {
    "trust": "信托",
    "employee_platform": "员工持股平台",
    "limited_partnership": "有限合伙",
    "asset_mgmt_product": "资管产品",
    "other": "其他",
}


@dataclass(frozen=True)
class Hit:
    """One rule hit, ready to become a ``flags`` row.

    ``subject`` / ``object`` are the two entities of the hit; ``path`` is the shortest graph
    path for path-based rules (empty for fact/overlap rules).
    """

    rule_id: str
    title: str
    severity: str
    subject: EntityRef
    object: EntityRef
    hops: int
    path: tuple[PathStep, ...] = ()
    detail: str = ""
    explanation: str = ""
    fact_ids: tuple[UUID, ...] = ()

    @property
    def pair(self) -> tuple[UUID, UUID]:
        return (self.subject.id, self.object.id)


@dataclass
class ExecutionOutcome:
    hits: list[Hit] = field(default_factory=list)
    targets: int = 0
    targets_with_data: int = 0
    data_insufficient: int = 0
    layers: dict[str, int] = field(default_factory=dict)
    #: Executor-specific annotations (KYB: ``cycles_truncated`` / ``incomplete``; terms: unit
    #: mismatches). The engine ignores them; they make the M2–M4 diagnostics testable.
    notes: dict[str, Any] = field(default_factory=dict)


@dataclass
class RunState:
    """Mutable state shared by the rules of one engine run.

    ``disclosure_gap`` (HK-05) needs the (subject, object) pairs already found by HK-01～HK-04 in
    *this* run; ``nodes`` caches graph node names so executors do not re-query the graph per hit.
    """

    hits_by_rule: dict[str, list[Hit]] = field(default_factory=dict)
    nodes: dict[UUID, GraphNode] = field(default_factory=dict)

    def record(self, rule_id: str, hits: Iterable[Hit]) -> None:
        self.hits_by_rule.setdefault(rule_id, []).extend(hits)

    def hits_for(self, rule_ids: Iterable[str]) -> list[Hit]:
        out: list[Hit] = []
        for rule_id in rule_ids:
            out.extend(self.hits_by_rule.get(str(rule_id), []))
        return out


@dataclass(frozen=True)
class ExecContext:
    index: FactIndex
    graph: GraphPort
    sets: EntitySets
    issuer: UUID
    thresholds: Mapping[str, Decimal]
    today: date | None = None
    state: RunState = field(default_factory=RunState)

    @property
    def group(self) -> frozenset[UUID]:
        return self.sets.issuer | self.sets.subsidiaries

    @property
    def day(self) -> date:
        return self.today or date.today()


# --------------------------------------------------------------------------- formatting helpers


def _fmt_decimal(value: Decimal) -> str:
    text = format(value.normalize(), "f")
    return text


def _pct(ratio: Decimal) -> str:
    return _fmt_decimal(ratio * Decimal(100))


def _entity_kind(value: Any) -> EntityKind:
    text = str(value or "company")
    mapping = {
        "natural_person": "person",
        "person": "person",
        "trust": "trust",
        "fund": "fund",
        "partnership": "company",
        "state": "company",
        "company": "company",
    }
    return EntityKind.model_validate(mapping.get(text, "company"))


def _ref(entity_id: UUID, name: str, kind: str = "company") -> EntityRef:
    return EntityRef(id=entity_id, kind=_entity_kind(kind), name=name or str(entity_id))


def _ref_from_node(node: GraphNode) -> EntityRef:
    return EntityRef(id=node.id, kind=node.kind, name=node.name, uscc=node.uscc)


def _node_map(graph: GraphPort, entity_ids: Iterable[UUID]) -> dict[UUID, GraphNode]:
    ids = sorted(set(entity_ids), key=str)
    if not ids:
        return {}
    result = neighbor_result(graph, ids, include_weak=True)
    nodes = {node.id: node for node in result.nodes}
    for entity_id in ids:
        nodes.setdefault(
            entity_id,
            GraphNode(
                id=entity_id, kind=_entity_kind(None), name=str(entity_id), is_issuer=False, is_private=False
            ),
        )
    return nodes


def _issuer_name(index: FactIndex, issuer: UUID) -> str:
    for kind in ("shareholder", "officer", "subsidiary"):
        for fact in index.verified(kind):
            payload = fact.payload
            for field_name in ("company_name", "parent_name"):
                value = payload.get(field_name)
                if isinstance(value, str) and fact.object_id == issuer and value:
                    return value
    return "发行人"


def _shares_for(index: FactIndex, group: frozenset[UUID], target: UUID) -> list[tuple[Decimal, int | None]]:
    shares: list[tuple[Decimal, int | None]] = []
    for kind in ("top_customer", "top_supplier"):
        for fact in index.verified(kind):
            if counterparty_id(fact, group) != target:
                continue
            ratio = ratio_of(fact.payload.get("share"))
            if ratio is None:
                continue
            year = fact.payload.get("year")
            shares.append((ratio, int(year) if isinstance(year, int) else None))
    return shares


def _below_share(index: FactIndex, group: frozenset[UUID], target: UUID, minimum: Decimal) -> bool:
    shares = _shares_for(index, group, target)
    return bool(shares) and max(share for share, _ in shares) < minimum


def _share_summary(index: FactIndex, group: frozenset[UUID], target: UUID) -> str | None:
    shares = _shares_for(index, group, target)
    if not shares:
        return None
    ratio, year = max(shares, key=lambda item: item[0])
    if year is None:
        return f"{_pct(ratio)}%"
    return f"{_pct(ratio)}%（{year} 年）"


def _path_detail(path: FoundPath) -> str:
    parts: list[str] = []
    for step in path.steps:
        src = step.src_ref.name
        dst = step.dst_ref.name
        rel = rel_type_of(step.rel_type)
        ratio = ratio_of(step.props.get("ratio"))
        if rel == "HOLDS":
            if ratio is not None:
                parts.append(f"{src} 持股 {_pct(ratio)}% → {dst}")
            else:
                parts.append(f"{src} 持股 → {dst}")
        elif rel == "DIRECTOR_OF":
            parts.append(f"{src} 担任 {dst} 董事")
        elif rel == "SUPERVISOR_OF":
            parts.append(f"{src} 担任 {dst} 监事")
        elif rel == "EXECUTIVE_OF":
            parts.append(f"{src} 担任 {dst} 高管")
        elif rel == "LEGAL_REP_OF":
            parts.append(f"{src} 担任 {dst} 法定代表人")
        elif rel == "CONTROLS":
            parts.append(f"{src} 控制 {dst}")
        elif rel == "ACTS_IN_CONCERT":
            parts.append(f"{src} 与 {dst} 一致行动")
        elif rel == "VOTING_PROXY":
            parts.append(f"{src} 的表决权由 {dst} 行使")
        elif rel == "FAMILY_OF":
            parts.append(f"{src} 与 {dst} 为亲属")
        elif rel == "SAME_ADDRESS":
            parts.append(f"{src} 与 {dst} 共用地址")
        elif rel == "SAME_CONTACT":
            parts.append(f"{src} 与 {dst} 共用联系方式")
        elif rel == "SAME_PERSON":
            parts.append(f"{src} 与 {dst} 为同一人")
        elif rel == "SAME_COMPANY":
            parts.append(f"{src} 与 {dst} 为同一公司")
        elif rel == "POSSIBLY_SAME_PERSON":
            parts.append(f"{src} 与 {dst} 疑似同一人")
        elif rel == "POSSIBLY_SAME_COMPANY":
            parts.append(f"{src} 与 {dst} 疑似同一公司")
        elif rel == "CUSTOMER_OF":
            parts.append(f"{src} 是 {dst} 的客户")
        elif rel == "SUPPLIER_OF":
            parts.append(f"{src} 是 {dst} 的供应商")
        else:
            parts.append(f"{src} → {dst}")
    return "；".join(parts)


def _payload_name(payload: Mapping[str, Any], field_name: str | None = None) -> str:
    if field_name:
        value = payload.get(field_name)
        if isinstance(value, str) and value:
            return value
    for key in (
        "counterparty_name",
        "vehicle_name",
        "party_name",
        "holder_name",
        "person_name",
        "investor_name",
        "org_name",
    ):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _money_wan(payload: Mapping[str, Any]) -> str | None:
    amount = payload.get("amount")
    value = as_decimal(amount.get("value")) if isinstance(amount, Mapping) else as_decimal(amount)
    if value is None:
        return None
    wan = value / Decimal(10000)
    return f"{wan.quantize(Decimal('0.01')):,.2f}"


def _fact_detail(kind: str, payload: Mapping[str, Any]) -> str:
    if kind in ("top_customer", "top_supplier"):
        parts: list[str] = []
        year = payload.get("year")
        if isinstance(year, int):
            parts.append(f"{year} 年")
        amount = _money_wan(payload)
        if amount:
            parts.append(f"交易金额 {amount} 万元")
        ratio = ratio_of(payload.get("share"))
        if ratio is not None:
            parts.append(f"占比 {_pct(ratio)}%")
        return "".join([parts[0]] + ["，" + p for p in parts[1:]]) if parts else ""
    if kind == "trust_or_platform":
        return _VEHICLE_TYPE_CN.get(str(payload.get("vehicle_type")), "其他")
    return ""


def _explain(rule: Rule, subject: str, obj: str, hops: int, detail: str) -> str:
    return rule.explanation.format(subject=subject, object=obj, hops=hops, detail=detail)


# --------------------------------------------------------------------------- path


def _exec_path(rule: Rule, ctx: ExecContext) -> ExecutionOutcome:
    params = rule.params
    sources = set(ctx.sets.get(str(params["sources"])))
    targets = set(ctx.sets.get(str(params["targets"])))
    excluded: set[UUID] = set()
    for name in params.get("exclude_sets", []):
        excluded |= ctx.sets.get(str(name))
    sources -= excluded
    targets -= excluded
    if params.get("exclude_disclosed"):
        targets -= ctx.sets.disclosed_related_parties

    minimum = as_decimal(params.get("target_min_share"))
    if minimum is not None:
        targets = {t for t in targets if not _below_share(ctx.index, ctx.group, t, minimum)}

    rel_types = [str(t) for t in params.get("rel_types", [])] or None
    include_weak = bool(params.get("include_weak", False))
    only_weak_last_hop = bool(params.get("only_weak_last_hop", False))
    max_hops = int(params["max_hops"])

    layers: dict[str, int] = {}
    targets_with_data: set[UUID] = set()
    if params.get("per_target_data_check"):
        data_edges = neighbor_result(ctx.graph, targets, include_weak=True).edges
        for edge in data_edges:
            if rel_type_of(edge.rel_type) not in DATA_REL_TYPES:
                continue
            for endpoint in (edge.src, edge.dst):
                if endpoint in targets:
                    targets_with_data.add(endpoint)
            if edge.src in targets or edge.dst in targets:
                provider = provider_of(edge.provider)
                layers[provider] = layers.get(provider, 0) + 1
    else:
        targets_with_data = set(targets)

    outcome = ExecutionOutcome(targets=len(targets), layers=layers)
    for target in sorted(targets, key=str):
        if params.get("per_target_data_check") and target not in targets_with_data:
            outcome.data_insufficient += 1
            continue
        outcome.targets_with_data += 1
        candidates = sources - {target}
        if not candidates:
            continue
        result = find_paths(
            ctx.graph,
            candidates,
            target,
            max_hops=max_hops,
            rel_types=rel_types,
            include_weak=include_weak,
            exclude_entities=excluded,
        )
        paths = result.paths
        if only_weak_last_hop:
            paths = [
                path
                for path in paths
                if any(rel_type_of(step.rel_type) in WEAK_REL_TYPES for step in path.steps)
            ]
        if not paths:
            continue
        best = min(paths, key=lambda p: (p.hops, len(p.steps)))
        detail = _path_detail(best)
        summary = _share_summary(ctx.index, ctx.group, target)
        if summary and "target_min_share" in params:
            detail = f"{summary}；{detail}" if detail else summary
        subject_ref = best.steps[0].src_ref
        object_ref = best.steps[-1].dst_ref
        fact_ids = tuple(fact_id for step in best.steps for fact_id in step.fact_ids)
        for step in best.steps:
            provider = provider_of(step.provider)
            outcome.layers[provider] = outcome.layers.get(provider, 0) + 1
        outcome.hits.append(
            Hit(
                rule_id=rule.id,
                title=rule.title,
                severity=rule.severity,
                subject=subject_ref,
                object=object_ref,
                hops=best.hops,
                path=tuple(best.steps),
                detail=detail,
                explanation=_explain(rule, subject_ref.name, object_ref.name, best.hops, detail),
                fact_ids=fact_ids,
            )
        )
    return outcome


# --------------------------------------------------------------------------- pairwise_path


def _concert_pairs(index: FactIndex) -> set[frozenset[UUID]]:
    pairs: set[frozenset[UUID]] = set()
    for fact in index.verified("concert_party"):
        if fact.subject_id is not None and fact.object_id is not None:
            pairs.add(frozenset({fact.subject_id, fact.object_id}))
    return pairs


def _exec_pairwise_path(rule: Rule, ctx: ExecContext) -> ExecutionOutcome:
    params = rule.params
    entities = set(ctx.sets.get(str(params["sources"])))
    excluded: set[UUID] = set()
    for name in params.get("exclude_sets", []):
        excluded |= ctx.sets.get(str(name))
    entities -= excluded
    if params.get("exclude_disclosed"):
        entities -= ctx.sets.disclosed_related_parties

    disclosed = ctx.sets.disclosed_related_parties
    concert = _concert_pairs(ctx.index) if params.get("exclude_disclosed") else set()
    ordered = sorted(entities, key=str)
    pairs = list(combinations(ordered, 2))

    include_weak = bool(params.get("include_weak", False))
    rel_types = [str(t) for t in params.get("rel_types", [])] or None
    max_hops = int(params["max_hops"])

    outcome = ExecutionOutcome(targets=len(pairs), targets_with_data=len(pairs))
    for left, right in pairs:
        if params.get("exclude_disclosed"):
            if left in disclosed or right in disclosed:
                continue
            if frozenset({left, right}) in concert:
                continue
        result = find_paths(
            ctx.graph,
            [left],
            right,
            max_hops=max_hops,
            rel_types=rel_types,
            include_weak=include_weak,
            exclude_entities=excluded,
        )
        if not result.paths:
            continue
        best = min(result.paths, key=lambda p: (p.hops, len(p.steps)))
        detail = _path_detail(best)
        subject_ref = best.steps[0].src_ref
        object_ref = best.steps[-1].dst_ref
        for step in best.steps:
            provider = provider_of(step.provider)
            outcome.layers[provider] = outcome.layers.get(provider, 0) + 1
        outcome.hits.append(
            Hit(
                rule_id=rule.id,
                title=rule.title,
                severity=rule.severity,
                subject=subject_ref,
                object=object_ref,
                hops=best.hops,
                path=tuple(best.steps),
                detail=detail,
                explanation=_explain(rule, subject_ref.name, object_ref.name, best.hops, detail),
                fact_ids=tuple(fact_id for step in best.steps for fact_id in step.fact_ids),
            )
        )
    return outcome


# --------------------------------------------------------------------------- fact_filter


def _fact_object_entity(fact: FactView, group: frozenset[UUID]) -> UUID | None:
    if fact.object_id is not None and fact.object_id not in group:
        return fact.object_id
    if fact.subject_id is not None and fact.subject_id not in group:
        return fact.subject_id
    return fact.object_id or fact.subject_id


def _matches(payload: Mapping[str, Any], where: Mapping[str, Any]) -> bool:
    for dotted, condition in where.items():
        value: Any = payload
        for part in str(dotted).split("."):
            if not isinstance(value, Mapping) or part not in value:
                value = None
                break
            value = value[part]
        if not isinstance(condition, Mapping):
            if value != condition:
                return False
            continue
        for operator, expected in condition.items():
            if operator == "eq":
                if not _values_equal(value, expected):
                    return False
            elif operator == "in":
                if not isinstance(expected, list) or not any(_values_equal(value, item) for item in expected):
                    return False
            elif operator == "gte":
                left, right = as_decimal(value), as_decimal(expected)
                if left is None or right is None or left < right:
                    return False
            elif operator == "lte":
                left, right = as_decimal(value), as_decimal(expected)
                if left is None or right is None or left > right:
                    return False
            else:
                return False
    return True


def _values_equal(left: Any, right: Any) -> bool:
    left_decimal, right_decimal = as_decimal(left), as_decimal(right)
    if left_decimal is not None and right_decimal is not None:
        return left_decimal == right_decimal
    return bool(left == right)


def _exec_fact_filter(rule: Rule, ctx: ExecContext) -> ExecutionOutcome:
    params = rule.params
    kinds = [kind for kind in str(params["kind"]).split("|") if kind]
    where = params.get("where") or {}
    object_field = params.get("object_field")
    object_field = str(object_field) if object_field else None

    facts = [fact for kind in kinds for fact in ctx.index.verified(kind)]
    outcome = ExecutionOutcome(targets=len(facts), targets_with_data=len(facts))
    seen: set[tuple[UUID, UUID]] = set()
    issuer_ref = _ref(ctx.issuer, _issuer_name(ctx.index, ctx.issuer), "company")
    for fact in facts:
        if not _matches(fact.payload, where):
            continue
        entity_id = _fact_object_entity(fact, ctx.group)
        if entity_id is None:
            continue
        name = _payload_name(fact.payload, object_field)
        kind = _entity_kind(
            fact.payload.get("holder_type")
            or fact.payload.get("party_type")
            or fact.payload.get("vehicle_type")
        )
        object_ref = _ref(entity_id, name, str(kind.root))
        key = (issuer_ref.id, object_ref.id)
        if key in seen:
            continue
        seen.add(key)
        detail = _fact_detail(fact.kind, fact.payload)
        outcome.hits.append(
            Hit(
                rule_id=rule.id,
                title=rule.title,
                severity=rule.severity,
                subject=issuer_ref,
                object=object_ref,
                hops=0,
                detail=detail,
                explanation=_explain(rule, issuer_ref.name, object_ref.name, 0, detail),
                fact_ids=(fact.id,),
            )
        )
    return outcome


# --------------------------------------------------------------------------- overlap


def _controllers(graph: GraphPort, start: UUID, hops: int) -> tuple[set[UUID], dict[str, int]]:
    reached: set[UUID] = set()
    layers: dict[str, int] = {}
    visited = {start}
    frontier = {start}
    for _ in range(hops):
        if not frontier:
            break
        result = neighbor_result(graph, frontier, rel_types=["HOLDS", "CONTROLS"], include_weak=False)
        next_frontier: set[UUID] = set()
        for edge in result.edges:
            # follow the relation upwards: src is the holder/controller, dst the controlled company
            if edge.dst not in frontier:
                continue
            rel = rel_type_of(edge.rel_type)
            if rel == "CONTROLS":
                next_frontier.add(edge.src)
            elif rel == "HOLDS":
                ratio = ratio_of(edge.props.get("ratio"))
                if ratio is not None and ratio > Decimal("0.5"):
                    next_frontier.add(edge.src)
            provider = provider_of(edge.provider)
            layers[provider] = layers.get(provider, 0) + 1
        next_frontier -= visited
        visited |= next_frontier
        reached |= next_frontier
        frontier = next_frontier
    return reached, layers


def _overlap_detail(entity: UUID, index: FactIndex, group: frozenset[UUID]) -> str:
    parts: list[str] = []
    for kind, label in (("top_customer", "客户"), ("top_supplier", "供应商")):
        for fact in index.verified(kind):
            if counterparty_id(fact, group) != entity:
                continue
            year = fact.payload.get("year")
            amount = _money_wan(fact.payload)
            text = f"{year} 年{label}" if isinstance(year, int) else label
            if amount:
                text += f"（{amount} 万元）"
            parts.append(text)
    return " / ".join(parts)


def _exec_overlap(rule: Rule, ctx: ExecContext) -> ExecutionOutcome:
    params = rule.params
    left = set(ctx.sets.get(str(params["left"])))
    right = set(ctx.sets.get(str(params["right"])))
    entity_ids = left | right
    nodes = _node_map(ctx.graph, entity_ids)
    outcome = ExecutionOutcome(targets=len(entity_ids), targets_with_data=len(entity_ids))

    def node_ref(entity_id: UUID) -> EntityRef:
        node = nodes.get(entity_id)
        if node is not None and node.name:
            return _ref_from_node(node)
        return _ref(entity_id, str(entity_id))

    seen: set[frozenset[UUID]] = set()
    for entity_id in sorted(left & right, key=str):
        detail = _overlap_detail(entity_id, ctx.index, ctx.group)
        object_ref = node_ref(entity_id)
        outcome.hits.append(
            Hit(
                rule_id=rule.id,
                title=rule.title,
                severity=rule.severity,
                subject=object_ref,
                object=object_ref,
                hops=0,
                detail=detail,
                explanation=_explain(rule, object_ref.name, object_ref.name, 0, detail),
            )
        )
        seen.add(frozenset({entity_id}))

    hops = int(params.get("same_controller_hops", 0) or 0)
    if hops > 0:
        controllers_left: dict[UUID, set[UUID]] = {}
        for entity_id in left:
            controllers, layers = _controllers(ctx.graph, entity_id, hops)
            controllers_left[entity_id] = controllers
            for provider, count in layers.items():
                outcome.layers[provider] = outcome.layers.get(provider, 0) + count
        for left_id in sorted(left, key=str):
            for right_id in sorted(right, key=str):
                if left_id == right_id or not controllers_left.get(left_id):
                    continue
                right_controllers, _ = _controllers(ctx.graph, right_id, hops)
                if not (controllers_left[left_id] & right_controllers):
                    continue
                key = frozenset({left_id, right_id})
                if key in seen:
                    continue
                seen.add(key)
                subject_ref, object_ref = node_ref(left_id), node_ref(right_id)
                detail = f"同一控制下：{subject_ref.name} / {object_ref.name}"
                outcome.hits.append(
                    Hit(
                        rule_id=rule.id,
                        title=rule.title,
                        severity=rule.severity,
                        subject=subject_ref,
                        object=object_ref,
                        hops=hops,
                        detail=detail,
                        explanation=_explain(rule, subject_ref.name, object_ref.name, hops, detail),
                    )
                )
    return outcome


# --------------------------------------------------------------------------- officer_concurrent_post


def _officer_person(fact: FactView, group: frozenset[UUID]) -> UUID | None:
    if fact.subject_id in group:
        return fact.object_id
    if fact.object_id in group:
        return fact.subject_id
    return fact.subject_id or fact.object_id


def _exec_officer_concurrent_post(rule: Rule, ctx: ExecContext) -> ExecutionOutcome:
    params = rule.params
    targets: set[UUID] = set()
    for name in params.get("post_targets", []):
        targets |= ctx.sets.get(str(name))

    target_nodes = _node_map(ctx.graph, targets)
    target_by_name: dict[str, UUID] = {node.name: node.id for node in target_nodes.values() if node.name}

    officer_facts = ctx.index.verified("officer")
    outcome = ExecutionOutcome(targets=len(officer_facts))
    seen: set[tuple[UUID, UUID]] = set()
    for fact in officer_facts:
        person_id = _officer_person(fact, ctx.group)
        if person_id is None:
            continue
        person_node = _node_map(ctx.graph, [person_id]).get(person_id)
        person_name = (
            person_node.name
            if person_node is not None and person_node.name != str(person_id)
            else str(fact.payload.get("person_name") or person_id)
        )
        neighbours = neighbor_result(ctx.graph, [person_id], rel_types=OFFICE_REL_TYPES, include_weak=False)
        neighbour_ids = {edge.dst if edge.src == person_id else edge.src for edge in neighbours.edges}
        if neighbour_ids:
            outcome.targets_with_data += 1
        for edge in neighbours.edges:
            provider = provider_of(edge.provider)
            outcome.layers[provider] = outcome.layers.get(provider, 0) + 1

        posts = fact.payload.get("concurrent_posts")
        if not isinstance(posts, list):
            continue
        for post in posts:
            if not isinstance(post, Mapping):
                continue
            org_name = post.get("org_name")
            if not isinstance(org_name, str) or not org_name:
                continue
            org_id: UUID | None = None
            if org_name in target_by_name:
                org_id = target_by_name[org_name]
            else:
                for neighbour in neighbour_ids & targets:
                    node = target_nodes.get(neighbour)
                    if node is not None and node.name == org_name:
                        org_id = neighbour
                        break
            if org_id is None:
                continue
            key = (person_id, org_id)
            if key in seen:
                continue
            seen.add(key)
            subject_ref = _ref(
                person_id, person_name, str(person_node.kind.root) if person_node else "person"
            )
            object_ref = _ref(org_id, org_name, "company")
            detail = str(post.get("position_text") or "")
            outcome.hits.append(
                Hit(
                    rule_id=rule.id,
                    title=rule.title,
                    severity=rule.severity,
                    subject=subject_ref,
                    object=object_ref,
                    hops=0,
                    detail=detail,
                    explanation=_explain(rule, subject_ref.name, object_ref.name, 0, detail),
                    fact_ids=(fact.id,),
                )
            )
    return outcome


# --------------------------------------------------------------------------- M2–M4 shared helpers


def _ensure_nodes(ctx: ExecContext, entity_ids: Iterable[UUID]) -> None:
    missing = [entity_id for entity_id in set(entity_ids) if entity_id not in ctx.state.nodes]
    if not missing:
        return
    for entity_id, node in _node_map(ctx.graph, missing).items():
        ctx.state.nodes.setdefault(entity_id, node)


def _name(ctx: ExecContext, entity_id: UUID | None, fallback: str = "") -> str:
    if entity_id is None:
        return fallback
    _ensure_nodes(ctx, [entity_id])
    node = ctx.state.nodes.get(entity_id)
    if node is not None and node.name and node.name != str(entity_id):
        return node.name
    return fallback or str(entity_id)


def _entity_ref(ctx: ExecContext, entity_id: UUID, name: str = "", kind: str = "company") -> EntityRef:
    _ensure_nodes(ctx, [entity_id])
    node = ctx.state.nodes.get(entity_id)
    entity_kind = str(node.kind.root) if node is not None else kind
    return _ref(entity_id, name or _name(ctx, entity_id), entity_kind)


def _issuer_ref(ctx: ExecContext) -> EntityRef:
    return _entity_ref(ctx, ctx.issuer, _issuer_name(ctx.index, ctx.issuer), "company")


def _count_layer(outcome: ExecutionOutcome, provider: str) -> None:
    outcome.layers[provider] = outcome.layers.get(provider, 0) + 1


def _path_providers(outcome: ExecutionOutcome, path: FoundPath) -> None:
    for step in path.steps:
        _count_layer(outcome, provider_of(step.provider))


def _path_fact_ids(path: FoundPath | Iterable[PathStep]) -> tuple[UUID, ...]:
    steps = path.steps if isinstance(path, FoundPath) else list(path)
    return tuple(fact_id for step in steps for fact_id in step.fact_ids)


def _last_ratio(path: FoundPath) -> Decimal | None:
    if not path.steps:
        return None
    return ratio_of(path.steps[-1].props.get("ratio"))


def _path_ratio_product(path: FoundPath) -> Decimal | None:
    product = Decimal(1)
    for step in path.steps:
        ratio = ratio_of(step.props.get("ratio"))
        if ratio is None:
            return None
        product *= ratio
    return product


def _approx_suffix(ctx: ExecContext, notes: Mapping[str, Any]) -> str:
    if notes.get("cycles_truncated"):
        return "（存在环形持股，比例为近似值）"
    if notes.get("incomplete"):
        return "（股权链不完整，结论为已算出的部分）"
    return ""


def _targets_with_edges(ctx: ExecContext, targets: Iterable[UUID]) -> tuple[set[UUID], dict[str, int]]:
    """Which targets have any graph edge, plus the provider counts of those edges."""
    target_set = set(targets)
    with_data: set[UUID] = set()
    layers: dict[str, int] = {}
    if not target_set:
        return with_data, layers
    result = neighbor_result(ctx.graph, target_set, include_weak=True)
    for edge in result.edges:
        touched = {edge.src, edge.dst} & target_set
        if not touched:
            continue
        with_data |= touched
        provider = provider_of(edge.provider)
        layers[provider] = layers.get(provider, 0) + 1
    return with_data, layers


# --------------------------------------------------------------------------- connected_party (HK-01～04)


def _office_edges(ctx: ExecContext, person: UUID) -> list[GraphEdge]:
    """Office edges between ``person`` and the issuer group."""
    result = neighbor_result(ctx.graph, [person], rel_types=list(OFFICE_REL_TYPES), include_weak=False)
    edges: list[GraphEdge] = []
    for edge in result.edges:
        other = edge.dst if edge.src == person else edge.src
        if other in ctx.group:
            edges.append(edge)
    return edges


def _office_tenure_detail(ctx: ExecContext, person: UUID, lookback_months: int) -> str | None:
    """Text for the office held (or ``None`` when the tenure does not overlap the lookback)."""
    edges = _office_edges(ctx, person)
    if not edges:
        return None
    facts = [fact for fact, officer in _officer_facts(ctx.index, ctx.group) if officer == person]
    overlapping = [fact for fact in facts if tenure_overlaps(fact, ctx.day, lookback_months)]
    if facts and not overlapping:
        return None
    fact = overlapping[0] if overlapping else (facts[0] if facts else None)
    positions = "、".join(sorted(positions_of(fact))) if fact is not None else ""
    employer = _name(ctx, ctx.issuer)
    if fact is not None:
        employer = str(fact.payload.get("company_name") or employer)
        end = as_date(fact.payload.get("term_end"))
        if end is not None:
            positions = (
                f"{positions}（任职至 {end.isoformat()}）" if positions else f"任职至 {end.isoformat()}"
            )
    if not positions:
        positions = "担任董事、监事或最高行政人员"
    return f"{positions} — {employer}"


def _officer_facts(index: FactIndex, group: frozenset[UUID]) -> list[tuple[FactView, UUID]]:
    out: list[tuple[FactView, UUID]] = []
    for fact in index.verified("officer"):
        if fact.subject_id in group and fact.object_id is not None:
            out.append((fact, fact.object_id))
        elif fact.object_id in group and fact.subject_id is not None:
            out.append((fact, fact.subject_id))
    return out


def _substantial_share_detail(ctx: ExecContext, target: UUID) -> str:
    from nexus_rules.service.sets import effective_shares

    ratio = effective_shares(ctx.index, ctx.issuer).get(target)
    if ratio is None:
        return "为主要股东"
    return f"直接或间接持股 {_pct(ratio)}%"


def _connected_subject(ctx: ExecContext, target: UUID) -> tuple[UUID, str, tuple[UUID, ...], int] | None:
    """Find the connected person (and evidence) behind ``target`` for HK-03 联系人."""
    control_ratio = threshold_decimal(ctx.thresholds, "control_ratio", "0.30")
    for person in sorted(ctx.sets.connected_persons, key=str):
        if person == target:
            continue
        family = neighbor_result(ctx.graph, [person], rel_types=["FAMILY_OF"], include_weak=False)
        for edge in family.edges:
            other = edge.dst if edge.src == person else edge.src
            if other == target:
                return person, "已披露的家族成员", (), 1
        result = find_paths(ctx.graph, [person], target, max_hops=2, rel_types=["HOLDS"], include_weak=False)
        candidates = [path for path in result.paths if (_last_ratio(path) or Decimal(0)) >= control_ratio]
        if candidates:
            best = min(candidates, key=lambda item: (item.hops, len(item.steps)))
            return person, _path_detail(best), _path_fact_ids(best), best.hops
    return None


def _exec_connected_party(rule: Rule, ctx: ExecContext) -> ExecutionOutcome:
    params = rule.params
    category = str(params["category"])
    targets = set(ctx.sets.get(str(params["targets"])))
    lookback_months = int(
        params.get("lookback_months") or threshold_decimal(ctx.thresholds, "lookback_months", "12")
    )
    subsidiary_ratio = as_decimal(params.get("subsidiary_voting_ratio")) or threshold_decimal(
        ctx.thresholds, "subsidiary_voting_ratio", "0.10"
    )

    with_data, layers = _targets_with_edges(ctx, targets)
    # Equity/office facts also count as data even without a graph edge (HK-02 shareholders).
    with_data |= {
        target
        for target in targets
        if target in ctx.sets.substantial_shareholders or target in ctx.sets.officers
    }
    outcome = ExecutionOutcome(targets=len(targets), layers=dict(layers))

    def target_ref(entity_id: UUID) -> EntityRef:
        return _entity_ref(ctx, entity_id)

    for target in sorted(targets, key=str):
        if target not in with_data:
            outcome.data_insufficient += 1
            continue
        outcome.targets_with_data += 1
        subject_id: UUID | None = None
        detail = ""
        fact_ids: tuple[UUID, ...] = ()
        hops = 0

        if category == "director_or_senior_management_12m":
            tenure = _office_tenure_detail(ctx, target, lookback_months)
            if tenure is None:
                continue
            subject_id, detail = target, tenure
            for edge in _office_edges(ctx, target):
                _count_layer(outcome, provider_of(edge.provider))

        elif category == "substantial_shareholder":
            if target not in ctx.sets.substantial_shareholders:
                continue
            subject_id, detail = target, _substantial_share_detail(ctx, target)

        elif category == "associate_of_connected_person":
            found = _connected_subject(ctx, target)
            if found is None:
                continue
            subject_id, detail, fact_ids, hops = found

        elif category == "connected_subsidiary":
            if target not in ctx.sets.subsidiaries and not _held_by_issuer(ctx, target):
                continue
            voting = _connected_voting(ctx, target, subsidiary_ratio)
            if voting is None:
                continue
            subject_id, detail, fact_ids, hops = voting

        if subject_id is None:
            continue
        object_ref = target_ref(target)
        subject_ref = target_ref(subject_id)
        outcome.hits.append(
            Hit(
                rule_id=rule.id,
                title=rule.title,
                severity=rule.severity,
                subject=subject_ref,
                object=object_ref,
                hops=hops,
                detail=detail,
                explanation=_explain(rule, subject_ref.name, object_ref.name, hops, detail),
                fact_ids=fact_ids,
            )
        )
    return outcome


def _held_by_issuer(ctx: ExecContext, target: UUID) -> bool:
    result = neighbor_result(ctx.graph, [target], rel_types=["HOLDS"], include_weak=False)
    for edge in result.edges:
        holder = edge.src if edge.dst == target else edge.dst
        if holder in ctx.sets.issuer:
            ratio = ratio_of(edge.props.get("ratio"))
            if ratio is not None and ratio >= Decimal("0.5"):
                return True
    return False


def _connected_voting(
    ctx: ExecContext, target: UUID, minimum: Decimal
) -> tuple[UUID, str, tuple[UUID, ...], int] | None:
    """Sum of a connected person's direct/indirect voting power in ``target`` ≥ ``minimum``."""
    best: tuple[Decimal, UUID, FoundPath] | None = None
    for person in sorted(ctx.sets.connected_persons, key=str):
        result = find_paths(ctx.graph, [person], target, max_hops=2, rel_types=["HOLDS"], include_weak=False)
        total = Decimal(0)
        for path in result.paths:
            product = _path_ratio_product(path)
            if product is not None:
                total += product
        if total < minimum:
            continue
        chosen = min(result.paths, key=lambda item: (item.hops, len(item.steps)))
        if best is None or total > best[0]:
            best = (total, person, chosen)
    if best is None:
        return None
    total, person, path = best
    detail = f"合计表决权 {_pct(total)}%（{_path_detail(path)}）"
    return person, detail, _path_fact_ids(path), path.hops


# --------------------------------------------------------------------------- disclosure_gap (HK-05)


def _transaction_years(ctx: ExecContext, counterparty: UUID) -> set[int]:
    years: set[int] = set()
    for kind in ("top_customer", "top_supplier", "related_transaction"):
        for fact in ctx.index.verified(kind):
            if counterparty_id(fact, ctx.group) != counterparty:
                continue
            year = fact.payload.get("year")
            if isinstance(year, int):
                years.add(year)
    return years


def _period_covers(period_text: str, years: set[int]) -> bool:
    if not years:
        return True
    return any(str(year) in period_text for year in years)


def _is_disclosed(ctx: ExecContext, disclosure_kind: str, counterparty: UUID, years: set[int]) -> bool:
    counterparty_name = _name(ctx, counterparty)
    for fact in ctx.index.verified(disclosure_kind):
        other = counterparty_id(fact, ctx.group)
        name = str(fact.payload.get("counterparty_name") or "")
        if other != counterparty and (not name or name != counterparty_name):
            continue
        period = str(fact.payload.get("period_text") or "")
        if _period_covers(period, years):
            return True
    return False


def _exec_disclosure_gap(rule: Rule, ctx: ExecContext) -> ExecutionOutcome:
    params = rule.params
    disclosure_kind = str(params["disclosure_kind"])
    connected_rules = [str(item) for item in params.get("connected_rules", [])]
    pairs: dict[tuple[UUID, UUID], Hit] = {}
    for hit in ctx.state.hits_for(connected_rules):
        pairs.setdefault((hit.subject.id, hit.object.id), hit)

    outcome = ExecutionOutcome(targets=len(pairs))
    if not pairs:
        return outcome

    rows = ctx.index.verified(disclosure_kind)
    for fact in rows:
        _count_layer(outcome, provider_of(getattr(fact, "provider", "document")))
    if not rows:
        handling = str(params.get("treat_missing_disclosure_chapter_as") or "data_insufficient")
        if handling == "data_insufficient":
            outcome.data_insufficient = len(pairs)
            return outcome
        # not_disclosed: everything connected is treated as an undisclosed connected transaction.
    outcome.targets_with_data = len(pairs)

    for (subject_id, object_id), origin in sorted(
        pairs.items(), key=lambda item: (str(item[0][0]), str(item[0][1]))
    ):
        years = _transaction_years(ctx, object_id)
        if rows and _is_disclosed(ctx, disclosure_kind, object_id, years):
            continue
        subject_ref = _entity_ref(ctx, subject_id, origin.subject.name)
        object_ref = _entity_ref(ctx, object_id, origin.object.name)
        detail = origin.detail or "构成 14A 章关连人士"
        outcome.hits.append(
            Hit(
                rule_id=rule.id,
                title=rule.title,
                severity=rule.severity,
                subject=subject_ref,
                object=object_ref,
                hops=0,
                detail=detail,
                explanation=_explain(rule, subject_ref.name, object_ref.name, 0, detail),
                fact_ids=origin.fact_ids,
            )
        )
    return outcome


# --------------------------------------------------------------------------- counterparty_condition (CN-05～07)


def _latest(rows: Iterable[RegistryFactView]) -> RegistryFactView | None:
    latest: RegistryFactView | None = None
    for row in rows:
        if latest is None or row.id.int > latest.id.int:
            latest = row
    return latest


def _transactions_for(ctx: ExecContext, target: UUID) -> list[tuple[FactView, int | None]]:
    out: list[tuple[FactView, int | None]] = []
    for kind in ("top_customer", "top_supplier", "related_transaction"):
        for fact in ctx.index.verified(kind):
            if counterparty_id(fact, ctx.group) != target:
                continue
            year = fact.payload.get("year")
            out.append((fact, year if isinstance(year, int) else None))
    return out


def _change_dates(rows: Iterable[RegistryFactView]) -> list[date]:
    dates: list[date] = []
    for row in rows:
        records = row.payload.get("records")
        if not isinstance(records, list):
            continue
        for record in records:
            if not isinstance(record, Mapping):
                continue
            item = str(record.get("item") or "")
            if "注销" not in item and "股权转让" not in item:
                continue
            changed = as_date(record.get("changed_on"))
            if changed is not None:
                dates.append(changed)
    return dates


def _exec_counterparty_condition(rule: Rule, ctx: ExecContext) -> ExecutionOutcome:
    params = rule.params
    check = str(params["check"])
    targets = set(ctx.sets.get(str(params["targets"])))
    lookback_years = int(
        params.get("lookback_years") or threshold_decimal(ctx.thresholds, "deregistered_lookback_years", "3")
    )
    established_within = int(
        params.get("established_within_months")
        or threshold_decimal(ctx.thresholds, "newly_established_months", "12")
    )
    min_share = as_decimal(params.get("min_share")) or threshold_decimal(
        ctx.thresholds, "new_customer_min_share", "0.05"
    )
    require_after = bool(params.get("require_transaction_after_change", True))
    cutoff = months_before(ctx.day, lookback_years * 12)

    with_data, layers = _targets_with_edges(ctx, targets)
    outcome = ExecutionOutcome(targets=len(targets), layers=dict(layers))
    issuer_ref = _issuer_ref(ctx)

    for target in sorted(targets, key=str):
        basic = _latest(ctx.index.registry_for("basic", target))
        changes = ctx.index.registry_for("change_record", target)
        for row in ([basic] if basic is not None else []) + list(changes):
            _count_layer(outcome, row.provider)
        has_registry = basic is not None or bool(changes)
        if not has_registry and target not in with_data:
            outcome.data_insufficient += 1
            continue
        outcome.targets_with_data += 1
        target_ref = _entity_ref(ctx, target)

        if check == "deregistered_after_transaction":
            status = str((basic.payload.get("status") if basic is not None else "") or "")
            change_dates = _change_dates(changes)
            deregistered_on = as_date(basic.payload.get("deregistered_on")) if basic is not None else None
            if status in {"deregistered", "revoked"} and deregistered_on is not None:
                change_dates.append(deregistered_on)
            if status not in {"deregistered", "revoked"} and not change_dates:
                continue
            change_date = max(change_dates) if change_dates else None
            if change_date is not None and change_date < cutoff:
                continue
            transactions = _transactions_for(ctx, target)
            if require_after:
                if change_date is None or not any(
                    year is not None and year >= change_date.year for _, year in transactions
                ):
                    continue
            if not transactions:
                continue
            years = sorted({year for _, year in transactions if year is not None})
            detail = "注销或股权转让"
            if change_date is not None:
                detail += f"（{change_date.isoformat()}）"
            if years:
                detail += f"后仍有 {years[0]}-{years[-1]} 年交易"
            outcome.hits.append(
                Hit(
                    rule_id=rule.id,
                    title=rule.title,
                    severity=rule.severity,
                    subject=issuer_ref,
                    object=target_ref,
                    hops=0,
                    detail=detail,
                    explanation=_explain(rule, issuer_ref.name, target_ref.name, 0, detail),
                    fact_ids=tuple(fact.id for fact, _ in transactions),
                )
            )

        elif check == "newly_established":
            established = as_date(basic.payload.get("established_on")) if basic is not None else None
            new_transactions: list[tuple[FactView, int]] = [
                (fact, year) for fact, year in _transactions_for(ctx, target) if year is not None
            ]
            if established is None or not new_transactions:
                continue
            earliest_year = min(year for _, year in new_transactions)
            months = (earliest_year - established.year) * 12 + (12 - established.month)
            if months > established_within:
                continue
            share = None
            for fact, year in new_transactions:
                if year != earliest_year:
                    continue
                ratio = ratio_of(fact.payload.get("share"))
                if ratio is not None and (share is None or ratio > share):
                    share = ratio
            if share is None or share < min_share:
                continue
            detail = f"成立于 {established.isoformat()}，{earliest_year} 年交易占比 {_pct(share)}%"
            fact_ids = tuple(fact.id for fact, year in new_transactions if year == earliest_year)
            outcome.hits.append(
                Hit(
                    rule_id=rule.id,
                    title=rule.title,
                    severity=rule.severity,
                    subject=issuer_ref,
                    object=target_ref,
                    hops=0,
                    detail=detail,
                    explanation=_explain(rule, issuer_ref.name, target_ref.name, 0, detail),
                    fact_ids=fact_ids,
                )
            )

        elif check == "former_employee":
            for person, name, end in _former_people(ctx, lookback_years):
                if not _person_links_target(ctx, person, name, target):
                    continue
                detail = f"{name} 曾任发行人董监高"
                if end is not None:
                    detail += f"（离任 {end.isoformat()}）"
                if basic is not None and basic.payload.get("status"):
                    detail += f"；{target_ref.name} 登记状态 {basic.payload.get('status')}"
                person_ref = _entity_ref(ctx, person, name, "person")
                outcome.hits.append(
                    Hit(
                        rule_id=rule.id,
                        title=rule.title,
                        severity=rule.severity,
                        subject=person_ref,
                        object=target_ref,
                        hops=0,
                        detail=detail,
                        explanation=_explain(rule, person_ref.name, target_ref.name, 0, detail),
                        fact_ids=_person_fact_ids(ctx, person),
                    )
                )
    return outcome


def _former_people(ctx: ExecContext, lookback_years: int) -> list[tuple[UUID, str, date | None]]:
    cutoff = months_before(ctx.day, lookback_years * 12)
    people: list[tuple[UUID, str, date | None]] = []
    for fact, person in _officer_facts(ctx.index, ctx.group):
        if person not in ctx.sets.former_officers:
            continue
        end = as_date(fact.payload.get("term_end"))
        if end is not None and end < cutoff:
            continue
        people.append((person, str(fact.payload.get("person_name") or _name(ctx, person)), end))
    return people


def _person_links_target(ctx: ExecContext, person: UUID, name: str, target: UUID) -> bool:
    result = neighbor_result(
        ctx.graph, [person], rel_types=["HOLDS", "DIRECTOR_OF", "EXECUTIVE_OF"], include_weak=False
    )
    for edge in result.edges:
        if {edge.src, edge.dst} == {person, target}:
            return True
    for row in ctx.index.registry_for("officer", target):
        officers = row.payload.get("officers")
        if not isinstance(officers, list):
            continue
        for officer in officers:
            if isinstance(officer, Mapping) and str(officer.get("person_name") or "") == name:
                return True
    return False


def _person_fact_ids(ctx: ExecContext, person: UUID) -> tuple[UUID, ...]:
    return tuple(fact.id for fact, officer in _officer_facts(ctx.index, ctx.group) if officer == person)


# --------------------------------------------------------------------------- bank_pattern (PV-01～05)


def _bank_counterparty_ref(ctx: ExecContext, txn: BankTxnView) -> EntityRef | None:
    if txn.counterparty_entity_id is None:
        return None
    return _entity_ref(ctx, txn.counterparty_entity_id, txn.counterparty_name or "")


def _bank_hit(
    rule: Rule,
    ctx: ExecContext,
    outcome: ExecutionOutcome,
    counterparty: EntityRef,
    detail: str,
    txns: Iterable[BankTxnView],
    seen: set[tuple[UUID, UUID]],
) -> None:
    key = (ctx.issuer, counterparty.id)
    if key in seen:
        return
    seen.add(key)
    issuer_ref = _issuer_ref(ctx)
    outcome.hits.append(
        Hit(
            rule_id=rule.id,
            title=rule.title,
            severity=rule.severity,
            subject=issuer_ref,
            object=counterparty,
            hops=0,
            detail=detail,
            explanation=_explain(rule, issuer_ref.name, counterparty.name, 0, detail),
            fact_ids=tuple(txn.id for txn in txns),
        )
    )


def _money(value: Decimal) -> str:
    return f"{value.quantize(Decimal('0.01')):,.2f}"


def _exec_bank_pattern(rule: Rule, ctx: ExecContext) -> ExecutionOutcome:
    params = rule.params
    pattern = str(params["pattern"])
    exclude_paired = bool(params.get("exclude_paired_transfers", True))
    transactions = [txn for txn in ctx.index.transactions() if not (exclude_paired and txn.is_paired)]
    outcome = ExecutionOutcome(targets=len(transactions), targets_with_data=len(transactions))
    seen: set[tuple[UUID, UUID]] = set()

    if pattern == "offsetting_flows":
        _bank_offsetting(rule, ctx, outcome, transactions, params, seen)
    elif pattern == "related_party_funds":
        _bank_related_party(rule, ctx, outcome, transactions, params, seen)
    elif pattern == "large_unusual":
        _bank_large(rule, ctx, outcome, transactions, params, seen)
    elif pattern == "personal_account_settlement":
        _bank_personal(rule, ctx, outcome, transactions, params, seen)
    elif pattern == "period_end_spike":
        _bank_period_end(rule, ctx, outcome, transactions, params, seen)
    return outcome


def _bank_offsetting(
    rule: Rule,
    ctx: ExecContext,
    outcome: ExecutionOutcome,
    transactions: list[BankTxnView],
    params: Mapping[str, Any],
    seen: set[tuple[UUID, UUID]],
) -> None:
    window = int(
        params.get("window_days") or threshold_decimal(ctx.thresholds, "offset_window_workdays", "5")
    )
    tolerance = as_decimal(params.get("ratio_threshold")) or threshold_decimal(
        ctx.thresholds, "offset_amount_tolerance", "0.05"
    )
    groups: dict[str, list[BankTxnView]] = {}
    for txn in transactions:
        groups.setdefault(txn.counterparty_key, []).append(txn)
    for key in sorted(groups):
        items = groups[key]
        best: tuple[Decimal, BankTxnView, BankTxnView] | None = None
        for out_txn in items:
            if out_txn.direction != "out":
                continue
            for in_txn in items:
                if in_txn.direction != "in":
                    continue
                if working_days_between(out_txn.txn_at.date(), in_txn.txn_at.date()) > window:
                    continue
                larger = max(out_txn.amount_value, in_txn.amount_value)
                if larger == 0:
                    continue
                difference = abs(out_txn.amount_value - in_txn.amount_value) / larger
                if difference > tolerance:
                    continue
                if best is None or difference < best[0]:
                    best = (difference, out_txn, in_txn)
        if best is None:
            continue
        difference, out_txn, in_txn = best
        ref = _bank_counterparty_ref(ctx, out_txn) or _bank_counterparty_ref(ctx, in_txn)
        if ref is None:
            continue
        detail = (
            f"{out_txn.txn_at.date().isoformat()} 付出 {_money(out_txn.amount_value)}，"
            f"{in_txn.txn_at.date().isoformat()} 收回 {_money(in_txn.amount_value)}，"
            f"金额相差 {_pct(difference)}%"
        )
        _bank_hit(rule, ctx, outcome, ref, detail, [out_txn, in_txn], seen)


def _issuer_side_ids(ctx: ExecContext, params: Mapping[str, Any]) -> set[UUID]:
    names = params.get("target_sets") or ["issuer_side"]
    ids: set[UUID] = set()
    for name in names:
        ids |= ctx.sets.get(str(name))
    return ids


def _bank_related_party(
    rule: Rule,
    ctx: ExecContext,
    outcome: ExecutionOutcome,
    transactions: list[BankTxnView],
    params: Mapping[str, Any],
    seen: set[tuple[UUID, UUID]],
) -> None:
    targets = _issuer_side_ids(ctx, params)
    _ensure_nodes(ctx, targets)
    names = {_name(ctx, entity): entity for entity in targets}
    groups: dict[tuple[UUID, str], list[BankTxnView]] = {}
    for txn in transactions:
        entity = txn.counterparty_entity_id or names.get(txn.counterparty_name or "")
        if entity is None or entity not in targets:
            continue
        groups.setdefault((entity, txn.direction), []).append(txn)
    for (entity, direction), items in sorted(groups.items(), key=lambda item: (str(item[0][0]), item[0][1])):
        total = sum((txn.amount_value for txn in items), Decimal(0))
        label = "收到" if direction == "in" else "付出"
        detail = f"{len(items)} 笔，合计{label} {_money(total)}"
        _bank_hit(rule, ctx, outcome, _entity_ref(ctx, entity), detail, items, seen)


def _bank_large(
    rule: Rule,
    ctx: ExecContext,
    outcome: ExecutionOutcome,
    transactions: list[BankTxnView],
    params: Mapping[str, Any],
    seen: set[tuple[UUID, UUID]],
) -> None:
    threshold = as_decimal(params.get("amount_threshold")) or threshold_decimal(
        ctx.thresholds, "large_amount", "1000000"
    )
    min_occurrences = int(params.get("min_occurrences") or 1)
    known = set(ctx.sets.counterparties)
    daily: dict[tuple[UUID, date], list[BankTxnView]] = {}
    for txn in transactions:
        entity = txn.counterparty_entity_id
        if entity is None or entity in known:
            continue
        daily.setdefault((entity, txn.txn_at.date()), []).append(txn)
    for (entity, day), items in sorted(daily.items(), key=lambda item: (str(item[0][0]), item[0][1])):
        total = sum((txn.amount_value for txn in items), Decimal(0))
        if len(items) < min_occurrences or total <= threshold:
            continue
        detail = f"{day.isoformat()} 当日 {len(items)} 笔，合计 {_money(total)}"
        _bank_hit(rule, ctx, outcome, _entity_ref(ctx, entity), detail, items, seen)


def _bank_personal(
    rule: Rule,
    ctx: ExecContext,
    outcome: ExecutionOutcome,
    transactions: list[BankTxnView],
    params: Mapping[str, Any],
    seen: set[tuple[UUID, UUID]],
) -> None:
    threshold = as_decimal(params.get("amount_threshold")) or threshold_decimal(
        ctx.thresholds, "personal_account_min_amount", "50000"
    )
    known = set(ctx.sets.customers) | set(ctx.sets.suppliers)
    groups: dict[UUID, list[BankTxnView]] = {}
    for txn in transactions:
        entity = txn.counterparty_entity_id
        if entity is None or entity not in known:
            continue
        if txn.account_type != "personal":
            continue
        if txn.amount_value <= threshold:
            continue
        groups.setdefault(entity, []).append(txn)
    for entity, items in sorted(groups.items(), key=lambda item: str(item[0])):
        total = sum((txn.amount_value for txn in items), Decimal(0))
        detail = f"个人账户往来 {len(items)} 笔，合计 {_money(total)}"
        _bank_hit(rule, ctx, outcome, _entity_ref(ctx, entity), detail, items, seen)


def _quarter_ends(day: date) -> list[date]:
    ends = [date(day.year, 3, 31), date(day.year, 6, 30), date(day.year, 9, 30), date(day.year, 12, 31)]
    ends.append(date(day.year - 1, 12, 31))
    ends.append(date(day.year + 1, 3, 31))
    return ends


def _bank_period_end(
    rule: Rule,
    ctx: ExecContext,
    outcome: ExecutionOutcome,
    transactions: list[BankTxnView],
    params: Mapping[str, Any],
    seen: set[tuple[UUID, UUID]],
) -> None:
    window = int(params.get("period_end_days") or threshold_decimal(ctx.thresholds, "period_end_days", "15"))
    threshold = as_decimal(params.get("amount_threshold")) or threshold_decimal(
        ctx.thresholds, "large_amount", "1000000"
    )
    min_occurrences = int(params.get("min_occurrences") or 1)
    counts: dict[tuple[UUID, date], int] = {}
    near_end: dict[tuple[UUID, date], list[BankTxnView]] = {}
    for txn in transactions:
        entity = txn.counterparty_entity_id
        if entity is None:
            continue
        end = min(_quarter_ends(txn.txn_at.date()), key=lambda item: abs((txn.txn_at.date() - item).days))
        if abs((txn.txn_at.date() - end).days) > window:
            continue
        counts[(entity, end)] = counts.get((entity, end), 0) + 1
        near_end.setdefault((entity, end), []).append(txn)
    for (entity, end), items in sorted(near_end.items(), key=lambda item: (str(item[0][0]), item[0][1])):
        if counts[(entity, end)] > min_occurrences:
            continue
        total = sum((txn.amount_value for txn in items), Decimal(0))
        if total <= threshold:
            continue
        detail = f"期末 {end.isoformat()} 前后 {len(items)} 笔，合计 {_money(total)}"
        _bank_hit(rule, ctx, outcome, _entity_ref(ctx, entity), detail, items, seen)


# --------------------------------------------------------------------------- terms_deviation (PV-06)


def _term_value(fact: FactView, field_name: str) -> tuple[Decimal | None, tuple[str, str]]:
    payload = fact.payload
    if field_name == "unit_price":
        money = payload.get("unit_price")
        if not isinstance(money, Mapping):
            return None, ("", "")
        unit = (str(money.get("currency") or ""), str(money.get("unit_text") or ""))
        return as_decimal(money.get("value")), unit
    if field_name == "credit_days":
        value = payload.get("credit_days")
        if isinstance(value, bool) or not isinstance(value, int):
            return None, ("", "")
        return Decimal(value), ("", "")
    return None, ("", "")


def _term_contract_ref(ctx: ExecContext, fact: FactView) -> EntityRef | None:
    entity = counterparty_id(fact, ctx.group)
    if entity is None:
        entity = fact.subject_id or fact.object_id
    if entity is None:
        return None
    return _entity_ref(ctx, entity, str(fact.payload.get("counterparty_name") or ""))


def _exec_terms_deviation(rule: Rule, ctx: ExecContext) -> ExecutionOutcome:
    params = rule.params
    field_name = str(params["field"])
    group_by = str(params.get("group_by") or "subject")
    max_deviation = as_decimal(params.get("max_deviation")) or threshold_decimal(
        ctx.thresholds, "terms_deviation_ratio", "0.30"
    )
    min_samples = int(params.get("min_samples") or 3)

    facts = list(ctx.index.verified("contract_term"))
    groups: dict[str, list[FactView]] = {}
    for fact in facts:
        key = str(fact.payload.get(group_by) or fact.payload.get("subject") or "")
        groups.setdefault(key, []).append(fact)

    outcome = ExecutionOutcome(targets=len(facts))
    for key in sorted(groups):
        items = groups[key]
        if len(items) < min_samples:
            outcome.data_insufficient += len(items)
            continue
        if field_name == "settlement":
            settlements = [str(fact.payload.get("settlement") or "") for fact in items]
            filled = [settlement for settlement in settlements if settlement]
            if len(filled) < min_samples:
                outcome.data_insufficient += len(items)
                continue
            mode = max(set(filled), key=settlements.count)
            outcome.targets_with_data += len(items)
            for fact, settlement in zip(items, settlements, strict=False):
                if not settlement or settlement == mode:
                    continue
                ref = _term_contract_ref(ctx, fact)
                if ref is None:
                    continue
                detail = f"结算方式「{settlement}」与同类多数「{mode}」不一致"
                outcome.hits.append(
                    Hit(
                        rule_id=rule.id,
                        title=rule.title,
                        severity=rule.severity,
                        subject=_issuer_ref(ctx),
                        object=ref,
                        hops=0,
                        detail=detail,
                        explanation=_explain(rule, _issuer_ref(ctx).name, ref.name, 0, detail),
                        fact_ids=(fact.id,),
                    )
                )
            continue

        pairs: list[tuple[FactView, Decimal, tuple[str, str]]] = []
        for fact in items:
            numeric, unit = _term_value(fact, field_name)
            if numeric is None:
                continue
            pairs.append((fact, numeric, unit))
        units = {unit for _, _, unit in pairs}
        if units and len(units) > 1:
            outcome.notes.setdefault("unit_mismatch", []).append(key)
            outcome.data_insufficient += len(items)
            continue
        if len(pairs) < min_samples:
            outcome.data_insufficient += len(items)
            continue
        median = statistics.median(numeric for _, numeric, _ in pairs)
        outcome.targets_with_data += len(items)
        for fact, numeric, _unit in pairs:
            if median == 0:
                continue
            deviation = abs(numeric - median) / abs(median)
            if deviation <= max_deviation:
                continue
            ref = _term_contract_ref(ctx, fact)
            if ref is None:
                continue
            label = {"unit_price": "单价", "credit_days": "信用期"}.get(field_name, field_name)
            sign = "+" if numeric > median else "-"
            detail = (
                f"{label} {_fmt_decimal(numeric)}，同类中位数 {_fmt_decimal(median)}"
                f"（偏离 {sign}{_pct(deviation)}%）"
            )
            outcome.hits.append(
                Hit(
                    rule_id=rule.id,
                    title=rule.title,
                    severity=rule.severity,
                    subject=_issuer_ref(ctx),
                    object=ref,
                    hops=0,
                    detail=detail,
                    explanation=_explain(rule, _issuer_ref(ctx).name, ref.name, 0, detail),
                    fact_ids=(fact.id,),
                )
            )
    return outcome


# --------------------------------------------------------------------------- address_overlap (PV-07)

_ADDRESS_NOISE = ("街道", "省", "市", "区", "县", "镇", "乡")


def normalize_address(value: Any) -> str:
    """NFKC, strip whitespace and administrative-division markers (PV-07)."""
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = "".join(text.split())
    for noise in _ADDRESS_NOISE:
        text = text.replace(noise, "")
    return text


def _address_segments(value: Any) -> list[str]:
    """Split an address into administrative segments (province/city/district/street)."""
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = "".join(text.split())
    for separator in ("街道", "省", "市", "区", "县", "镇", "乡"):
        text = text.replace(separator, "\x00")
    return [part for part in text.split("\x00") if part]


def addresses_match(left: Any, right: Any) -> bool:
    """Whether two addresses are the same at the most specific common administrative level.

    ``广东省深圳市南山区科技园路1号`` matches ``深圳市南山区科技园路1号`` (province omitted) but
    ``北京市朝阳区X`` never matches ``上海市朝阳区X``.
    """
    left_parts, right_parts = _address_segments(left), _address_segments(right)
    if not left_parts or not right_parts:
        return False
    common = min(len(left_parts), len(right_parts))
    return left_parts[-common:] == right_parts[-common:]


def _exec_address_overlap(rule: Rule, ctx: ExecContext) -> ExecutionOutcome:
    params = rule.params
    visit_field = str(params["visit_field"])
    entity_field = str(params.get("entity_field") or "registered_address")
    min_name_length = int(params.get("min_name_length") or 2)
    visits = list(ctx.index.verified("visit_record"))
    outcome = ExecutionOutcome(targets=len(visits))
    rows = [row for row in ctx.index.registry("basic") if row.entity_id is not None]
    for row in rows:
        _count_layer(outcome, row.provider)
    candidates: dict[UUID, RegistryFactView] = {
        row.entity_id: row for row in rows if row.entity_id is not None
    }
    _ensure_nodes(ctx, candidates)

    for fact in visits:
        raw = str(fact.payload.get(visit_field) or "").strip()
        visit_subject = counterparty_id(fact, ctx.group)
        if not raw:
            continue
        if visit_field == "address":
            matched = None
            for entity_id, row in candidates.items():
                address = row.payload.get(entity_field)
                if not address or entity_id == visit_subject:
                    continue
                if addresses_match(address, raw):
                    matched = entity_id
                    break
            if matched is None:
                continue
            subject_ref = _entity_ref(ctx, matched)
            object_ref = _entity_ref(ctx, visit_subject) if visit_subject is not None else subject_ref
            detail = f"走访地址与 {subject_ref.name} 的注册地址一致"
        else:
            if len(raw) < min_name_length:
                continue
            matched = None
            if entity_field == "name":
                for entity_id, row in candidates.items():
                    if entity_id != visit_subject and str(row.payload.get("name") or "") == raw:
                        matched = entity_id
                        break
            if matched is None:
                for entity_id in candidates:
                    if entity_id != visit_subject and _name(ctx, entity_id) == raw:
                        matched = entity_id
                        break
            if matched is None:
                continue
            subject_ref = _entity_ref(ctx, matched)
            object_ref = _entity_ref(ctx, visit_subject) if visit_subject is not None else subject_ref
            detail = f"走访记录中的「{raw}」与图谱实体 {subject_ref.name} 同名"
        outcome.targets_with_data += 1
        outcome.hits.append(
            Hit(
                rule_id=rule.id,
                title=rule.title,
                severity=rule.severity,
                subject=subject_ref,
                object=object_ref,
                hops=0,
                detail=detail,
                explanation=_explain(rule, subject_ref.name, object_ref.name, 0, detail),
                fact_ids=(fact.id,),
            )
        )
    return outcome


# --------------------------------------------------------------------------- ubo (KYB-01～03)

_CONTROL_TYPE_MAP = {
    "voting_proxy": "voting_proxy",
    "concert_action": "concert_action",
    "agreement_control": "agreement_control",
    "nominee_holding": "agreement_control",
    "other": "agreement_control",
}


def _ubo_fact_ids(path: Iterable[Mapping[str, Any]]) -> tuple[UUID, ...]:
    ids: list[UUID] = []
    for step in path:
        for raw in step.get("fact_ids") or []:
            try:
                ids.append(UUID(str(raw)))
            except ValueError:
                continue
    return tuple(ids)


def _exec_ubo(rule: Rule, ctx: ExecContext) -> ExecutionOutcome:
    params = rule.params
    roots: set[UUID] = set()
    for name in params.get("root_sets") or ["issuer"]:
        roots |= ctx.sets.get(str(name))
    threshold = as_decimal(params.get("threshold")) or threshold_decimal(
        ctx.thresholds, "ubo_threshold", "0.25"
    )
    max_hops = int(params.get("max_hops") or threshold_decimal(ctx.thresholds, "max_hops", "10"))
    treat_cycle_as: Literal["approximate", "truncate"] = (
        "truncate" if str(params.get("treat_cycle_as") or "") == "truncate" else "approximate"
    )
    control_kinds = [str(kind) for kind in params.get("control_kinds") or []]
    fallback = str(params.get("fallback") or "none")

    outcome = ExecutionOutcome(targets=len(roots))
    compute = getattr(ctx.graph, "compute_ubo", None)
    if compute is None:
        outcome.notes["incomplete"] = True
        return outcome

    totals: dict[UUID, Decimal] = {}
    owners: dict[UUID, Any] = {}
    root_of: dict[UUID, UUID] = {}
    root_ids = sorted(roots, key=str)
    for root in root_ids:
        result = compute(
            UboQuery(
                root_entity_id=root,
                threshold=_fmt_decimal(threshold),
                max_hops=max_hops,
                treat_cycle_as=treat_cycle_as,
            )
        )
        outcome.notes["incomplete"] = bool(outcome.notes.get("incomplete")) or result.incomplete
        outcome.notes["cycles_truncated"] = (
            bool(outcome.notes.get("cycles_truncated")) or result.cycles_truncated
        )
        for provider, count in result.layers.items():
            outcome.layers[provider] = outcome.layers.get(provider, 0) + count
        outcome.targets_with_data += 1
        for owner in result.owners:
            if owner.person_entity_id is None:
                continue
            ratio = as_decimal(owner.ratio)
            if ratio is None:
                continue
            totals[owner.person_entity_id] = totals.get(owner.person_entity_id, Decimal(0)) + ratio
            owners.setdefault(owner.person_entity_id, owner)
            root_of.setdefault(owner.person_entity_id, root)

    suffix = _approx_suffix(ctx, outcome.notes)
    default_root = root_ids[0] if root_ids else ctx.issuer
    identified = {person: ratio for person, ratio in totals.items() if ratio >= threshold}

    # KYB-03 (fallback=senior_management) is the fallback branch: it never duplicates KYB-01's
    # equity owners, it only lists executives when nobody reaches the threshold.
    if fallback == "senior_management":
        if not identified:
            _ubo_senior_fallback(rule, ctx, outcome, suffix)
        return outcome

    for person_id, ratio in sorted(identified.items(), key=lambda item: (-item[1], str(item[0]))):
        owner = owners[person_id]
        person_ref = _entity_ref(ctx, person_id, owner.person_name, "person")
        issuer_ref = _entity_ref(ctx, root_of.get(person_id, default_root), "")
        detail = f"合计持股 {_pct(ratio)}%{suffix}"
        outcome.hits.append(
            Hit(
                rule_id=rule.id,
                title=rule.title,
                severity=rule.severity,
                subject=issuer_ref,
                object=person_ref,
                hops=len(owner.path),
                detail=detail,
                explanation=_explain(rule, issuer_ref.name, person_ref.name, len(owner.path), detail),
                fact_ids=_ubo_fact_ids(owner.path),
            )
        )

    if control_kinds:
        equity_people = set(identified)
        controls = _control_people(ctx, control_kinds)
        for person_id, control_type, name, detail, fact_ids in controls:
            if person_id in equity_people:
                continue
            equity_people.add(person_id)
            person_ref = _entity_ref(ctx, person_id, name, "person")
            issuer_ref = _entity_ref(ctx, default_root, "")
            full_detail = f"{detail}（{control_type}）{suffix}"
            outcome.hits.append(
                Hit(
                    rule_id=rule.id,
                    title=rule.title,
                    severity=rule.severity,
                    subject=issuer_ref,
                    object=person_ref,
                    hops=0,
                    detail=full_detail,
                    explanation=_explain(rule, issuer_ref.name, person_ref.name, 0, full_detail),
                    fact_ids=fact_ids,
                )
            )
    return outcome


def _control_people(
    ctx: ExecContext, kinds: Iterable[str]
) -> list[tuple[UUID, str, str, str, tuple[UUID, ...]]]:
    wanted = set(kinds)
    found: list[tuple[UUID, str, str, str, tuple[UUID, ...]]] = []
    seen: set[tuple[UUID, str]] = set()

    def add(person: UUID | None, control_type: str, name: str, detail: str, fact: FactView) -> None:
        if person is None or person in ctx.group:
            return
        key = (person, control_type)
        if key in seen:
            return
        seen.add(key)
        found.append((person, control_type, name, detail, (fact.id,)))

    if "control_arrangement" in wanted:
        for fact in ctx.index.verified("control_arrangement"):
            person = fact.subject_id if fact.subject_id not in ctx.group else fact.object_id
            control_type = _CONTROL_TYPE_MAP.get(str(fact.payload.get("control_type")), "agreement_control")
            add(
                person,
                control_type,
                str(fact.payload.get("controller_name") or ""),
                str(fact.payload.get("basis_text") or "存在协议控制"),
                fact,
            )
    if "voting_proxy" in wanted:
        for fact in ctx.index.verified("voting_proxy"):
            person = (
                fact.object_id
                if fact.object_id is not None and fact.object_id not in ctx.group
                else fact.subject_id
            )
            add(
                person,
                "voting_proxy",
                str(fact.payload.get("proxy_name") or ""),
                str(fact.payload.get("basis_text") or "存在表决权委托"),
                fact,
            )
    if "concert_party" in wanted:
        for fact in ctx.index.verified("concert_party"):
            for person in (fact.subject_id, fact.object_id):
                add(
                    person,
                    "concert_action",
                    _name(ctx, person) if person is not None else "",
                    str(fact.payload.get("basis_text") or "存在一致行动安排"),
                    fact,
                )
    return found


def _ubo_senior_fallback(rule: Rule, ctx: ExecContext, outcome: ExecutionOutcome, suffix: str) -> None:
    allowed = {"chairman", "ceo", "cfo", "director"}
    issuer_ref = _issuer_ref(ctx)
    seen: set[UUID] = set()
    for fact, person in _officer_facts(ctx.index, ctx.group):
        if person in seen or not (positions_of(fact) & allowed):
            continue
        seen.add(person)
        name = str(fact.payload.get("person_name") or _name(ctx, person))
        person_ref = _entity_ref(ctx, person, name, "person")
        detail = f"兜底列出高级管理人员（证件信息待客户提供）{suffix}"
        outcome.hits.append(
            Hit(
                rule_id=rule.id,
                title=rule.title,
                severity=rule.severity,
                subject=issuer_ref,
                object=person_ref,
                hops=0,
                detail=detail,
                explanation=_explain(rule, issuer_ref.name, person_ref.name, 0, detail),
                fact_ids=(fact.id,),
            )
        )


# --------------------------------------------------------------------------- dispatch

_EXECUTORS = {
    "path": _exec_path,
    "pairwise_path": _exec_pairwise_path,
    "fact_filter": _exec_fact_filter,
    "overlap": _exec_overlap,
    "officer_concurrent_post": _exec_officer_concurrent_post,
    "connected_party": _exec_connected_party,
    "disclosure_gap": _exec_disclosure_gap,
    "counterparty_condition": _exec_counterparty_condition,
    "bank_pattern": _exec_bank_pattern,
    "terms_deviation": _exec_terms_deviation,
    "address_overlap": _exec_address_overlap,
    "ubo": _exec_ubo,
}


def execute(rule: Rule, ctx: ExecContext) -> ExecutionOutcome:
    try:
        executor = _EXECUTORS[rule.executor]
    except KeyError as exc:  # pragma: no cover - loader schema restricts executors
        raise ValueError(f"unknown executor: {rule.executor}") from exc
    outcome = executor(rule, ctx)
    ctx.state.record(rule.id, outcome.hits)
    return outcome
