"""Rule executors: path, pairwise_path, fact_filter, overlap, officer_concurrent_post.

Semantics are defined in ``services/rules/README.md#executor``. Each executor is pure and only
talks to the ``GraphPort`` / ``FactsPort`` views; the engine owns requirement checks, cross-rule
dedupe and coverage aggregation.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from itertools import combinations
from typing import Any
from uuid import UUID

from nexus_contracts.generated.internal import EntityKind, EntityRef, FoundPath, GraphNode, PathStep
from nexus_rules.service.loader import Rule
from nexus_rules.service.sets import (
    DATA_REL_TYPES,
    WEAK_REL_TYPES,
    EntitySets,
    FactIndex,
    FactView,
    GraphPort,
    as_decimal,
    counterparty_id,
    find_paths,
    neighbor_result,
    provider_of,
    ratio_of,
    rel_type_of,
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


@dataclass(frozen=True)
class ExecContext:
    index: FactIndex
    graph: GraphPort
    sets: EntitySets
    issuer: UUID
    thresholds: Mapping[str, Decimal]

    @property
    def group(self) -> frozenset[UUID]:
        return self.sets.issuer | self.sets.subsidiaries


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


# --------------------------------------------------------------------------- dispatch

_EXECUTORS = {
    "path": _exec_path,
    "pairwise_path": _exec_pairwise_path,
    "fact_filter": _exec_fact_filter,
    "overlap": _exec_overlap,
    "officer_concurrent_post": _exec_officer_concurrent_post,
}


def execute(rule: Rule, ctx: ExecContext) -> ExecutionOutcome:
    try:
        executor = _EXECUTORS[rule.executor]
    except KeyError as exc:  # pragma: no cover - loader schema restricts executors
        raise ValueError(f"unknown executor: {rule.executor}") from exc
    return executor(rule, ctx)
