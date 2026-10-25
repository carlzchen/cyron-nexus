"""Rule engine behaviour against the real cn_ipo rule set with in-memory facts/graph.

Covers every acceptance criterion of T12 and every cn_ipo rule with a hit, a non-hit and a
data_insufficient example, plus the three listed edge cases.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from decimal import Decimal
from itertools import count
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from nexus_contracts.generated.internal import (
    EdgeStrength,
    EntityKind,
    EntityRef,
    FoundPath,
    GraphBackend,
    GraphEdge,
    GraphNode,
    NeighborQuery,
    NeighborResult,
    PathQuery,
    PathQueryResult,
    PathStep,
    Provider,
    RelType,
)
from nexus_rules.service import (
    EngineResult,
    FactView,
    RuleSet,
    load_ruleset,
    run_ruleset,
)
from nexus_rules.service.sets import WEAK_REL_TYPES

REPO = Path(__file__).resolve().parents[4]
CN_IPO = REPO / "contracts/rulesets/cn_ipo.yaml"

ISSUER = UUID(int=1)
SHAREHOLDER = UUID(int=2)
DIRECTOR = UUID(int=3)
CUSTOMER = UUID(int=4)
SUPPLIER = UUID(int=5)
CONTROLLER = UUID(int=6)
Q = UUID(int=7)
ALPHA = UUID(int=8)
BETA = UUID(int=9)
OTHER = UUID(int=10)
OTHER_2 = UUID(int=11)
TRUST = UUID(int=12)


@pytest.fixture(scope="module")
def cn_ipo() -> RuleSet:
    return load_ruleset(CN_IPO.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- in-memory fakes


_EDGE_KEYS = count(1)


def _kind(value: str) -> EntityKind:
    return EntityKind.model_validate(value)


def node(entity_id: UUID, name: str, kind: str = "company", is_issuer: bool = False) -> GraphNode:
    return GraphNode(id=entity_id, kind=_kind(kind), name=name, is_issuer=is_issuer, is_private=False)


def edge(
    src: UUID,
    dst: UUID,
    rel: str,
    *,
    ratio: str | None = None,
    strength: str | None = None,
    provider: str = "document",
) -> GraphEdge:
    effective_strength = strength or ("weak" if rel in WEAK_REL_TYPES else "strong")
    props: dict[str, Any] = {}
    if ratio is not None:
        props["ratio"] = ratio
    return GraphEdge(
        edge_key=f"{next(_EDGE_KEYS):064x}",
        rel_type=RelType.model_validate(rel),
        src=src,
        dst=dst,
        strength=EdgeStrength.model_validate(effective_strength),
        provider=Provider.model_validate(provider),
        as_of=None,
        props=props,
    )


class FakeGraph:
    """Undirected BFS over an in-memory edge list, mirroring the graph service contract."""

    def __init__(self, nodes: Iterable[GraphNode] = (), edges: Iterable[GraphEdge] = ()) -> None:
        self._nodes = {item.id: item for item in nodes}
        self._edges = list(edges)

    def _node(self, entity_id: UUID) -> GraphNode:
        return self._nodes.get(
            entity_id,
            GraphNode(
                id=entity_id,
                kind=_kind("company"),
                name=str(entity_id),
                is_issuer=False,
                is_private=False,
            ),
        )

    def _ref(self, entity_id: UUID) -> EntityRef:
        item = self._node(entity_id)
        return EntityRef(id=item.id, kind=item.kind, name=item.name, uscc=item.uscc)

    def _allowed(self, item: GraphEdge, query: PathQuery) -> bool:
        rel = str(item.rel_type.root)
        if not query.include_weak and rel in WEAK_REL_TYPES:
            return False
        if query.rel_types is not None:
            return rel in {str(allowed.root) for allowed in query.rel_types}
        return True

    def _step(self, item: GraphEdge, current: UUID) -> PathStep:
        forward = item.src == current
        src, dst = (item.src, item.dst) if forward else (item.dst, item.src)
        return PathStep(
            edge_key=item.edge_key,
            rel_type=item.rel_type,
            src=src,
            dst=dst,
            src_ref=self._ref(src),
            dst_ref=self._ref(dst),
            provider=item.provider,
            fact_ids=[],
            props=dict(item.props),
        )

    def find_paths(self, query: PathQuery) -> PathQueryResult:
        excluded = set(query.exclude_entities)
        paths: list[FoundPath] = []
        for source in query.sources:
            queue: deque[tuple[UUID, tuple[PathStep, ...]]] = deque([(source, ())])
            visited = {source}
            while queue:
                current, steps = queue.popleft()
                if len(steps) >= query.max_hops:
                    continue
                for item in self._edges:
                    if not self._allowed(item, query):
                        continue
                    if item.src == current:
                        nxt = item.dst
                    elif item.dst == current:
                        nxt = item.src
                    else:
                        continue
                    if nxt in visited:
                        continue
                    if nxt in excluded and nxt not in query.targets:
                        continue
                    new_steps = (*steps, self._step(item, current))
                    visited.add(nxt)
                    if nxt in query.targets:
                        paths.append(
                            FoundPath(source=source, target=nxt, hops=len(new_steps), steps=list(new_steps))
                        )
                    else:
                        queue.append((nxt, new_steps))
        return PathQueryResult(
            paths=paths,
            backend=GraphBackend.model_validate("pg_snapshot"),
            truncated=False,
        )

    def neighbors(self, query: NeighborQuery) -> NeighborResult:
        ids = set(query.entity_ids)
        allowed_types = {str(item.root) for item in query.rel_types} if query.rel_types is not None else None
        edges = [
            item
            for item in self._edges
            if (item.src in ids or item.dst in ids)
            and (allowed_types is None or str(item.rel_type.root) in allowed_types)
            and (query.include_weak or str(item.rel_type.root) not in WEAK_REL_TYPES)
        ]
        node_ids = set(ids) | {item.src for item in edges} | {item.dst for item in edges}
        return NeighborResult(
            edges=edges,
            nodes=[self._node(entity_id) for entity_id in node_ids],
            backend=GraphBackend.model_validate("pg_snapshot"),
        )


class FakeFacts:
    def __init__(self, issuer: UUID, facts: Iterable[FactView]) -> None:
        self._issuer = issuer
        self._facts = list(facts)

    def facts(self, kind: str) -> list[FactView]:
        return [fact for fact in self._facts if fact.kind == kind]

    def issuer_entity_id(self) -> UUID:
        return self._issuer


# --------------------------------------------------------------------------- fact builders


def fact(
    kind: str,
    subject: UUID | None = None,
    obj: UUID | None = None,
    verify: str = "verified",
    **payload: Any,
) -> FactView:
    return FactView(kind=kind, payload=payload, subject_id=subject, object_id=obj, verify_status=verify)


def shareholder(holder: UUID, ratio: str | None = "0.20", name: str = "股东甲") -> FactView:
    payload: dict[str, Any] = {
        "holder_name": name,
        "holder_type": "company",
        "company_name": "发行人",
        "is_direct": True,
    }
    if ratio is not None:
        payload["ratio"] = {"value": ratio}
    return fact("shareholder", holder, ISSUER, **payload)


def officer(person: UUID, name: str = "董事丙", **extra: Any) -> FactView:
    return fact(
        "officer",
        person,
        ISSUER,
        person_name=name,
        company_name="发行人",
        positions=["director"],
        position_text="董事",
        **extra,
    )


def top_customer(
    counterparty: UUID,
    share: str | None = "0.18",
    name: str = "客户丁",
    natural: bool = False,
    year: int = 2024,
    amount: str = "12345678.90",
) -> FactView:
    payload: dict[str, Any] = {
        "counterparty_name": name,
        "year": year,
        "amount": {"value": amount, "currency": "CNY", "unit_text": "万元"},
        "is_natural_person": natural,
    }
    if share is not None:
        payload["share"] = {"value": share}
    return fact("top_customer", ISSUER, counterparty, **payload)


def top_supplier(counterparty: UUID, share: str | None = "0.12", name: str = "供应商戊") -> FactView:
    payload: dict[str, Any] = {
        "counterparty_name": name,
        "year": 2023,
        "amount": {"value": "5000000", "currency": "CNY", "unit_text": "万元"},
        "is_natural_person": False,
    }
    if share is not None:
        payload["share"] = {"value": share}
    return fact("top_supplier", ISSUER, counterparty, **payload)


def disclosed(party: UUID, category: str = "other", name: str = "已披露方") -> FactView:
    return fact(
        "disclosed_related_party",
        party,
        ISSUER,
        party_name=name,
        party_type="company",
        relation_category=category,
        relation_text="测试",
    )


# --------------------------------------------------------------------------- helpers


def run(
    rule_set: RuleSet,
    facts: FakeFacts,
    graph: FakeGraph,
    rule_ids: Iterable[str] | None = None,
    thresholds: dict[str, Decimal | str] | None = None,
) -> EngineResult:
    return run_ruleset(rule_set, facts, graph, thresholds, rule_ids=rule_ids)


def hits(result: EngineResult, rule_id: str) -> list[Any]:
    return [hit for hit in result.hits if hit.rule_id == rule_id]


def insufficient(result: EngineResult, rule_id: str) -> list[Any]:
    return [item for item in result.insufficient if item.rule_id == rule_id]


def coverage(result: EngineResult, rule_id: str) -> Any:
    return next(item for item in result.coverage if item.rule_id == rule_id)


def base_graph() -> FakeGraph:
    return FakeGraph(
        nodes=[
            node(ISSUER, "发行人", is_issuer=True),
            node(SHAREHOLDER, "股东甲"),
            node(DIRECTOR, "董事丙", "person"),
            node(CUSTOMER, "客户丁"),
            node(Q, "董事戊", "person"),
        ],
        edges=[
            edge(Q, SHAREHOLDER, "EXECUTIVE_OF"),
            edge(Q, CUSTOMER, "DIRECTOR_OF"),
        ],
    )


def base_facts() -> FakeFacts:
    return FakeFacts(
        ISSUER,
        [shareholder(SHAREHOLDER, "0.20"), officer(DIRECTOR), top_customer(CUSTOMER, "0.18")],
    )


# --------------------------------------------------------------------------- AC1 / CN-01


def test_cn01_hit_two_hop_path(cn_ipo: RuleSet) -> None:
    """AC1: customer -> director -> issuer shareholder is one hit with a 2-step path."""
    result = run(cn_ipo, base_facts(), base_graph(), ["CN-01"])

    found = hits(result, "CN-01")
    assert len(found) == 1
    hit = found[0]
    assert hit.subject.id == SHAREHOLDER
    assert hit.object.id == CUSTOMER
    assert hit.hops == 2
    assert len(hit.path) == 2
    assert hit.severity == "high"
    assert "客户丁" in hit.explanation
    assert "股东甲" in hit.detail

    cov = coverage(result, "CN-01")
    assert cov.targets == 1
    assert cov.targets_with_data == 1
    assert cov.hits == 1
    assert cov.data_insufficient == 0
    assert cov.layers["document"] >= 1


def test_cn01_no_hit_for_disclosed_counterparty(cn_ipo: RuleSet) -> None:
    facts = base_facts()
    facts._facts.append(disclosed(CUSTOMER))
    result = run(cn_ipo, facts, base_graph(), ["CN-01"])

    assert hits(result, "CN-01") == []
    assert insufficient(result, "CN-01") == []
    assert coverage(result, "CN-01").targets == 0


def test_cn01_data_insufficient_when_counterparty_has_no_equity_or_office_edges(cn_ipo: RuleSet) -> None:
    """AC5: every counterparty lacks equity/office edges -> one flag, targets_with_data = 0."""
    facts = base_facts()
    graph = FakeGraph(nodes=[node(ISSUER, "发行人", is_issuer=True), node(CUSTOMER, "客户丁")])
    result = run(cn_ipo, facts, graph, ["CN-01"])

    assert hits(result, "CN-01") == []
    flags = insufficient(result, "CN-01")
    assert len(flags) == 1
    assert "counterparty_side_data" in flags[0].missing_requirements
    assert flags[0].severity == "info"
    assert "交易对手方的股权与任职数据" in flags[0].explanation

    cov = coverage(result, "CN-01")
    assert cov.targets == 1
    assert cov.targets_with_data == 0
    assert cov.hits == 0
    assert cov.data_insufficient == 1


def test_cn01_data_insufficient_when_shareholder_facts_missing(cn_ipo: RuleSet) -> None:
    facts = FakeFacts(ISSUER, [officer(DIRECTOR), top_customer(CUSTOMER)])
    result = run(cn_ipo, facts, base_graph(), ["CN-01"])

    flags = insufficient(result, "CN-01")
    assert len(flags) == 1
    assert flags[0].missing_requirements == ("shareholder",)
    assert flags[0].dedupe_key == "CN-01:-:-"
    assert coverage(result, "CN-01").data_insufficient == 1


# --------------------------------------------------------------------------- AC2 / CN-02


def test_cn02_does_not_report_pair_already_hit_by_cn01(cn_ipo: RuleSet) -> None:
    """AC2: same (subject, object) hit by CN-01 is suppressed by exclude_if_hit_by."""
    result = run(cn_ipo, base_facts(), base_graph(), ["CN-01", "CN-02"])

    assert len(hits(result, "CN-01")) == 1
    assert hits(result, "CN-02") == []
    cov = coverage(result, "CN-02")
    assert cov.hits == 0
    assert cov.targets_with_data == 1
    assert cov.data_insufficient == 0


def test_cn02_hit_with_weak_relation(cn_ipo: RuleSet) -> None:
    graph = FakeGraph(
        nodes=[
            node(ISSUER, "发行人", is_issuer=True),
            node(SHAREHOLDER, "股东甲"),
            node(DIRECTOR, "董事丙", "person"),
            node(CUSTOMER, "客户丁"),
            node(Q, "疑似关联人", "person"),
        ],
        edges=[
            edge(SHAREHOLDER, Q, "POSSIBLY_SAME_PERSON"),
            edge(Q, CUSTOMER, "DIRECTOR_OF"),
        ],
    )
    facts = FakeFacts(
        ISSUER,
        [
            shareholder(SHAREHOLDER, "0.20"),
            officer(DIRECTOR),
            top_customer(CUSTOMER, "0.182"),
        ],
    )
    result = run(cn_ipo, facts, graph, ["CN-01", "CN-02"])

    assert hits(result, "CN-01") == []
    found = hits(result, "CN-02")
    assert len(found) == 1
    assert found[0].object.id == CUSTOMER
    assert found[0].detail.startswith("18.2%")
    assert found[0].hops == 2


def test_cn02_no_hit_below_target_min_share(cn_ipo: RuleSet) -> None:
    facts = FakeFacts(
        ISSUER,
        [shareholder(SHAREHOLDER, "0.20"), officer(DIRECTOR), top_customer(CUSTOMER, "0.05")],
    )
    result = run(cn_ipo, facts, base_graph(), ["CN-02"])

    assert hits(result, "CN-02") == []
    assert insufficient(result, "CN-02") == []
    assert coverage(result, "CN-02").targets == 0


def test_cn02_data_insufficient_without_counterparty_side_data(cn_ipo: RuleSet) -> None:
    graph = FakeGraph(nodes=[node(ISSUER, "发行人", is_issuer=True), node(CUSTOMER, "客户丁")])
    result = run(cn_ipo, base_facts(), graph, ["CN-02"])

    flags = insufficient(result, "CN-02")
    assert len(flags) == 1
    assert "counterparty_side_data" in flags[0].missing_requirements
    assert coverage(result, "CN-02").targets_with_data == 0


# --------------------------------------------------------------------------- CN-03


def test_cn03_hit_for_natural_person_customer(cn_ipo: RuleSet) -> None:
    facts = FakeFacts(
        ISSUER,
        [
            top_customer(
                CUSTOMER,
                "0.031",
                name="张三",
                natural=True,
                amount="12345678.90",
            )
        ],
    )
    result = run(cn_ipo, facts, FakeGraph(), ["CN-03"])

    found = hits(result, "CN-03")
    assert len(found) == 1
    assert found[0].object.name == "张三"
    assert "1,234.57 万元" in found[0].detail
    assert "3.1%" in found[0].detail


def test_cn03_no_hit_for_company_customer(cn_ipo: RuleSet) -> None:
    facts = FakeFacts(ISSUER, [top_customer(CUSTOMER, natural=False)])
    result = run(cn_ipo, facts, FakeGraph(), ["CN-03"])
    assert hits(result, "CN-03") == []


def test_cn03_data_insufficient_without_customer_or_supplier_facts(cn_ipo: RuleSet) -> None:
    result = run(cn_ipo, FakeFacts(ISSUER, []), FakeGraph(), ["CN-03"])
    flags = insufficient(result, "CN-03")
    assert len(flags) == 1
    assert "top_customer" in flags[0].missing_requirements
    assert "top_supplier" in flags[0].missing_requirements


# --------------------------------------------------------------------------- AC3 / CN-04


def test_cn04_hit_when_entity_is_both_customer_and_supplier(cn_ipo: RuleSet) -> None:
    """AC3: one entity in customers and suppliers produces a hit."""
    facts = FakeFacts(ISSUER, [top_customer(CUSTOMER), top_supplier(CUSTOMER)])
    graph = FakeGraph(nodes=[node(CUSTOMER, "同一主体")])
    result = run(cn_ipo, facts, graph, ["CN-04"])

    found = hits(result, "CN-04")
    assert len(found) == 1
    assert found[0].subject.id == CUSTOMER
    assert found[0].object.id == CUSTOMER
    assert "2024 年客户" in found[0].detail
    assert "2023 年供应商" in found[0].detail


def test_cn04_no_hit_when_customer_and_supplier_are_unrelated(cn_ipo: RuleSet) -> None:
    facts = FakeFacts(ISSUER, [top_customer(CUSTOMER), top_supplier(SUPPLIER)])
    graph = FakeGraph(
        nodes=[node(CUSTOMER, "客户丁"), node(SUPPLIER, "供应商戊")],
        edges=[edge(CONTROLLER, CUSTOMER, "CONTROLS"), edge(OTHER, SUPPLIER, "CONTROLS")],
    )
    result = run(cn_ipo, facts, graph, ["CN-04"])
    assert hits(result, "CN-04") == []


def test_cn04_hit_via_same_controller(cn_ipo: RuleSet) -> None:
    facts = FakeFacts(ISSUER, [top_customer(CUSTOMER), top_supplier(SUPPLIER)])
    graph = FakeGraph(
        nodes=[node(CUSTOMER, "客户丁"), node(SUPPLIER, "供应商戊"), node(CONTROLLER, "同一控制方")],
        edges=[
            edge(CONTROLLER, CUSTOMER, "CONTROLS"),
            edge(CONTROLLER, SUPPLIER, "HOLDS", ratio="0.51"),
        ],
    )
    result = run(cn_ipo, facts, graph, ["CN-04"])

    found = hits(result, "CN-04")
    assert len(found) == 1
    assert {found[0].subject.id, found[0].object.id} == {CUSTOMER, SUPPLIER}
    assert "同一控制下" in found[0].detail


def test_cn04_data_insufficient_without_supplier_facts(cn_ipo: RuleSet) -> None:
    facts = FakeFacts(ISSUER, [top_customer(CUSTOMER)])
    result = run(cn_ipo, facts, FakeGraph(), ["CN-04"])
    flags = insufficient(result, "CN-04")
    assert len(flags) == 1
    assert flags[0].missing_requirements == ("top_supplier",)


# --------------------------------------------------------------------------- CN-08


def test_cn08_hit_for_weak_only_path(cn_ipo: RuleSet) -> None:
    facts = FakeFacts(ISSUER, [shareholder(SHAREHOLDER), top_customer(CUSTOMER)])
    graph = FakeGraph(
        nodes=[
            node(ISSUER, "发行人", is_issuer=True),
            node(SHAREHOLDER, "股东甲"),
            node(CUSTOMER, "客户丁"),
        ],
        edges=[edge(SHAREHOLDER, CUSTOMER, "SAME_ADDRESS")],
    )
    result = run(cn_ipo, facts, graph, ["CN-08"])

    found = hits(result, "CN-08")
    assert len(found) == 1
    assert found[0].object.id == CUSTOMER
    assert "共用地址" in found[0].detail


def test_cn08_no_hit_for_strong_only_path(cn_ipo: RuleSet) -> None:
    facts = FakeFacts(ISSUER, [shareholder(SHAREHOLDER), top_customer(CUSTOMER)])
    graph = FakeGraph(
        nodes=[
            node(ISSUER, "发行人", is_issuer=True),
            node(SHAREHOLDER, "股东甲"),
            node(CUSTOMER, "客户丁"),
        ],
        edges=[edge(SHAREHOLDER, CUSTOMER, "HOLDS", ratio="0.3")],
    )
    result = run(cn_ipo, facts, graph, ["CN-08"])
    assert hits(result, "CN-08") == []


def test_cn08_data_insufficient_without_counterparties(cn_ipo: RuleSet) -> None:
    facts = FakeFacts(ISSUER, [shareholder(SHAREHOLDER)])
    result = run(cn_ipo, facts, FakeGraph(), ["CN-08"])
    flags = insufficient(result, "CN-08")
    assert len(flags) == 1
    assert "top_customer" in flags[0].missing_requirements


# --------------------------------------------------------------------------- AC4 / CN-09


def _cn09_graph() -> FakeGraph:
    return FakeGraph(
        nodes=[
            node(ISSUER, "发行人", is_issuer=True),
            node(ALPHA, "股东甲"),
            node(BETA, "股东乙"),
            node(Q, "中间人", "person"),
        ],
        edges=[edge(Q, ALPHA, "DIRECTOR_OF"), edge(Q, BETA, "DIRECTOR_OF")],
    )


def test_cn09_no_hit_and_no_insufficient_without_concert_party_facts(cn_ipo: RuleSet) -> None:
    """AC4: a missing allow_empty kind means "确实没有" and never yields data_insufficient."""
    facts = FakeFacts(ISSUER, [shareholder(ALPHA, name="股东甲"), shareholder(BETA, name="股东乙")])
    result = run(cn_ipo, facts, _cn09_graph(), ["CN-09"])

    assert hits(result, "CN-09") == []
    assert insufficient(result, "CN-09") == []
    assert coverage(result, "CN-09").hits == 0


def test_cn09_hit_between_shareholders(cn_ipo: RuleSet) -> None:
    facts = FakeFacts(
        ISSUER,
        [
            shareholder(ALPHA, name="股东甲"),
            shareholder(BETA, name="股东乙"),
            fact(
                "concert_party",
                OTHER,
                OTHER_2,
                parties=["甲", "乙"],
                basis_text="测试",
            ),
        ],
    )
    result = run(cn_ipo, facts, _cn09_graph(), ["CN-09"])

    found = hits(result, "CN-09")
    assert len(found) == 1
    assert {found[0].subject.id, found[0].object.id} == {ALPHA, BETA}
    assert found[0].hops == 2


def test_cn09_no_hit_for_declared_concert_pair(cn_ipo: RuleSet) -> None:
    facts = FakeFacts(
        ISSUER,
        [
            shareholder(ALPHA, name="股东甲"),
            shareholder(BETA, name="股东乙"),
            fact("concert_party", ALPHA, BETA, parties=["甲", "乙"], basis_text="已披露"),
        ],
    )
    result = run(cn_ipo, facts, _cn09_graph(), ["CN-09"])
    assert hits(result, "CN-09") == []


def test_cn09_data_insufficient_without_shareholder_facts(cn_ipo: RuleSet) -> None:
    facts = FakeFacts(
        ISSUER,
        [fact("concert_party", OTHER, OTHER_2, parties=["甲", "乙"], basis_text="测试")],
    )
    result = run(cn_ipo, facts, _cn09_graph(), ["CN-09"])
    flags = insufficient(result, "CN-09")
    assert len(flags) == 1
    assert flags[0].missing_requirements == ("shareholder",)


# --------------------------------------------------------------------------- CN-10


def test_cn10_hit_for_officer_concurrent_post(cn_ipo: RuleSet) -> None:
    facts = FakeFacts(
        ISSUER,
        [
            officer(
                DIRECTOR,
                concurrent_posts=[{"org_name": "客户丁", "position_text": "董事"}],
            ),
            top_customer(CUSTOMER, name="客户丁"),
        ],
    )
    graph = FakeGraph(
        nodes=[node(DIRECTOR, "董事丙", "person"), node(CUSTOMER, "客户丁")],
        edges=[edge(DIRECTOR, CUSTOMER, "DIRECTOR_OF")],
    )
    result = run(cn_ipo, facts, graph, ["CN-10"])

    found = hits(result, "CN-10")
    assert len(found) == 1
    assert found[0].subject.id == DIRECTOR
    assert found[0].object.id == CUSTOMER
    assert found[0].detail == "董事"


def test_cn10_no_hit_when_post_org_is_not_a_counterparty(cn_ipo: RuleSet) -> None:
    facts = FakeFacts(
        ISSUER,
        [
            officer(
                DIRECTOR,
                concurrent_posts=[{"org_name": "无关公司", "position_text": "董事"}],
            ),
            top_customer(CUSTOMER, name="客户丁"),
        ],
    )
    graph = FakeGraph(
        nodes=[node(DIRECTOR, "董事丙", "person"), node(CUSTOMER, "客户丁")],
        edges=[edge(DIRECTOR, CUSTOMER, "DIRECTOR_OF")],
    )
    result = run(cn_ipo, facts, graph, ["CN-10"])
    assert hits(result, "CN-10") == []


def test_cn10_data_insufficient_without_officer_facts(cn_ipo: RuleSet) -> None:
    facts = FakeFacts(ISSUER, [top_customer(CUSTOMER)])
    result = run(cn_ipo, facts, FakeGraph(), ["CN-10"])
    flags = insufficient(result, "CN-10")
    assert len(flags) == 1
    assert flags[0].missing_requirements == ("officer",)


# --------------------------------------------------------------------------- CN-11


def test_cn11_hit_for_employee_holding_platform(cn_ipo: RuleSet) -> None:
    facts = FakeFacts(
        ISSUER,
        [
            fact(
                "trust_or_platform",
                ISSUER,
                TRUST,
                vehicle_name="员工持股平台一号",
                vehicle_type="employee_platform",
                holding_company_name="发行人",
            )
        ],
    )
    result = run(cn_ipo, facts, FakeGraph(nodes=[node(TRUST, "员工持股平台一号")]), ["CN-11"])

    found = hits(result, "CN-11")
    assert len(found) == 1
    assert found[0].object.name == "员工持股平台一号"
    assert found[0].detail == "员工持股平台"
    assert found[0].severity == "info"


def test_cn11_no_hit_for_other_vehicle_type(cn_ipo: RuleSet) -> None:
    facts = FakeFacts(
        ISSUER,
        [
            fact(
                "trust_or_platform",
                ISSUER,
                TRUST,
                vehicle_name="普通载体",
                vehicle_type="other",
                holding_company_name="发行人",
            )
        ],
    )
    result = run(cn_ipo, facts, FakeGraph(), ["CN-11"])
    assert hits(result, "CN-11") == []


def test_cn11_missing_allow_empty_kind_is_not_data_insufficient(cn_ipo: RuleSet) -> None:
    result = run(cn_ipo, FakeFacts(ISSUER, []), FakeGraph(), ["CN-11"])
    assert hits(result, "CN-11") == []
    assert insufficient(result, "CN-11") == []
    assert coverage(result, "CN-11").data_insufficient == 0


# --------------------------------------------------------------------------- edge cases


def test_same_person_edge_is_strong_and_participates_in_cn01(cn_ipo: RuleSet) -> None:
    graph = FakeGraph(
        nodes=[
            node(ISSUER, "发行人", is_issuer=True),
            node(SHAREHOLDER, "股东甲"),
            node(DIRECTOR, "董事丙", "person"),
            node(CUSTOMER, "客户丁"),
            node(Q, "同名董事", "person"),
        ],
        edges=[
            edge(SHAREHOLDER, Q, "SAME_PERSON", provider="review"),
            edge(Q, CUSTOMER, "DIRECTOR_OF"),
        ],
    )
    result = run(cn_ipo, base_facts(), graph, ["CN-01"])

    found = hits(result, "CN-01")
    assert len(found) == 1
    assert found[0].hops == 2
    assert "同一人" in found[0].detail
    assert found[0].path[0].provider.root == "review"


def test_decimal_comparison_treats_0_10_and_0_1_as_equal(cn_ipo: RuleSet) -> None:
    definition = """
code: cn_ipo
version: 1.0.0
jurisdiction: cn
rules:
  - id: CN-99
    title: 测试十进制比较
    explanation: "{object} 占比 {detail}"
    severity: low
    sac_refs: ["1-1-1"]
    requires_all: []
    executor: fact_filter
    params:
      kind: top_customer
      where:
        share.value: { eq: "0.10" }
      object_field: counterparty_name
"""
    rule_set = load_ruleset(definition)
    facts = FakeFacts(ISSUER, [top_customer(CUSTOMER, share="0.1", name="客户丁")])
    result = run(rule_set, facts, FakeGraph(), ["CN-99"])
    assert len(hits(result, "CN-99")) == 1
