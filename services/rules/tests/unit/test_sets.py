"""Entity-set computation (services/rules/README.md#实体集合) with in-memory facts/graph."""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest

from nexus_contracts.generated.internal import (
    EdgeStrength,
    EntityKind,
    GraphBackend,
    GraphEdge,
    GraphNode,
    NeighborQuery,
    NeighborResult,
    Provider,
    RelType,
)
from nexus_rules.service import FactView, build_entity_sets
from nexus_rules.service.sets import WEAK_REL_TYPES

ISSUER = UUID(int=1)
A = UUID(int=2)
B = UUID(int=3)
C = UUID(int=4)
D = UUID(int=5)
P1 = UUID(int=6)
P2 = UUID(int=7)
P3 = UUID(int=8)
SUB = UUID(int=9)
CONTROLLER = UUID(int=10)
C1 = UUID(int=11)
C2 = UUID(int=12)
C3 = UUID(int=13)
C4 = UUID(int=14)
C5 = UUID(int=15)
HALF = UUID(int=16)
CUSTOMER = UUID(int=17)
SUPPLIER = UUID(int=18)
DISCLOSED = UUID(int=19)
FLAT = UUID(int=20)


class FakeFacts:
    def __init__(self, issuer: UUID, facts: Iterable[FactView]) -> None:
        self._issuer = issuer
        self._facts = list(facts)

    def facts(self, kind: str) -> list[FactView]:
        return [fact for fact in self._facts if fact.kind == kind]

    def issuer_entity_id(self) -> UUID:
        return self._issuer


class FakeGraph:
    def __init__(self, edges: Iterable[GraphEdge] = ()) -> None:
        self._edges = list(edges)

    def neighbors(self, query: NeighborQuery) -> NeighborResult:
        ids = set(query.entity_ids)
        allowed = {str(item.root) for item in query.rel_types} if query.rel_types is not None else None
        edges = [
            item
            for item in self._edges
            if (item.src in ids or item.dst in ids)
            and (allowed is None or str(item.rel_type.root) in allowed)
            and (query.include_weak or str(item.rel_type.root) not in WEAK_REL_TYPES)
        ]
        node_ids = set(ids) | {item.src for item in edges} | {item.dst for item in edges}
        return NeighborResult(
            edges=edges,
            nodes=[
                GraphNode(
                    id=entity_id,
                    kind=EntityKind.model_validate("company"),
                    name=str(entity_id),
                    is_issuer=entity_id == ISSUER,
                    is_private=False,
                )
                for entity_id in node_ids
            ],
            backend=GraphBackend.model_validate("pg_snapshot"),
        )


def edge(src: UUID, dst: UUID, rel: str, ratio: str | None = None, key: str = "0") -> GraphEdge:
    return GraphEdge(
        edge_key=key.zfill(64),
        rel_type=RelType.model_validate(rel),
        src=src,
        dst=dst,
        strength=EdgeStrength.model_validate("weak" if rel in WEAK_REL_TYPES else "strong"),
        provider=Provider.model_validate("document"),
        as_of=None,
        props={"ratio": ratio} if ratio is not None else {},
    )


def fact(
    kind: str,
    subject: UUID | None,
    obj: UUID | None,
    verify: str = "verified",
    **payload: Any,
) -> FactView:
    return FactView(kind=kind, payload=payload, subject_id=subject, object_id=obj, verify_status=verify)


def shareholder(
    holder: UUID, held: UUID = ISSUER, ratio: str | None = "0.20", verify: str = "verified"
) -> FactView:
    payload: dict[str, Any] = {
        "holder_name": "持有人",
        "holder_type": "company",
        "company_name": "被持股公司",
        "is_direct": held == ISSUER,
    }
    if ratio is not None:
        payload["ratio"] = {"value": ratio}
    return fact("shareholder", holder, held, verify=verify, **payload)


def sets_for(
    facts: list[FactView], graph: FakeGraph | None = None, thresholds: dict[str, Any] | None = None
) -> Any:
    return build_entity_sets(FakeFacts(ISSUER, facts), graph or FakeGraph(), thresholds)


def test_ac6_three_percent_shareholder_is_not_in_issuer_side() -> None:
    """AC6: issuer_side only includes shareholders at or above shareholder_min_ratio."""
    facts = [
        shareholder(A, ratio="0.06"),
        shareholder(B, ratio="0.03"),
        fact(
            "officer",
            P1,
            ISSUER,
            person_name="董事",
            company_name="发行人",
            positions=["director"],
            position_text="董事",
        ),
    ]
    sets = sets_for(facts, thresholds={"shareholder_min_ratio": "0.05"})

    assert A in sets.shareholders
    assert B not in sets.shareholders
    assert A in sets.issuer_side
    assert B not in sets.issuer_side
    assert sets.issuer == frozenset({ISSUER})
    assert P1 in sets.issuer_side


def test_shareholder_without_ratio_is_kept() -> None:
    sets = sets_for([shareholder(C, ratio=None)], thresholds={"shareholder_min_ratio": "0.05"})
    assert C in sets.shareholders


def test_indirect_shareholder_ratio_is_multiplied_along_the_chain() -> None:
    facts = [
        shareholder(A, ISSUER, "0.60"),
        shareholder(B, A, "0.50"),
        shareholder(C, A, "0.03"),
        shareholder(D, B, "0.10"),
    ]
    sets = sets_for(facts, thresholds={"shareholder_min_ratio": "0.05"})

    assert A in sets.shareholders
    assert B in sets.shareholders  # 0.6 * 0.5 = 0.30
    assert C not in sets.shareholders  # 1.8%
    assert D not in sets.shareholders  # 3%


def test_circular_shareholding_terminates() -> None:
    facts = [
        shareholder(A, ISSUER, "0.20"),
        shareholder(B, A, "0.60"),
        shareholder(A, B, "0.40"),
    ]
    sets = sets_for(facts, thresholds={"shareholder_min_ratio": "0.05"})

    assert A in sets.shareholders
    assert B in sets.shareholders


def test_decimal_threshold_compares_0_10_and_0_1_as_equal() -> None:
    facts = [shareholder(A, ratio="0.10"), shareholder(B, ratio="0.099")]
    sets = sets_for(facts, thresholds={"shareholder_min_ratio": Decimal("0.1")})

    assert A in sets.shareholders
    assert B not in sets.shareholders


def test_unverified_facts_are_ignored() -> None:
    facts = [
        shareholder(FLAT, ratio="0.50", verify="unverified"),
        fact("officer", P1, ISSUER, verify="unverified"),
    ]
    sets = sets_for(facts, thresholds={"shareholder_min_ratio": "0.05"})

    assert sets.shareholders == frozenset()
    assert sets.officers == frozenset()
    assert sets.issuer_side == frozenset({ISSUER})


def test_officers_include_issuer_and_subsidiary_but_not_unrelated_companies() -> None:
    facts = [
        fact(
            "subsidiary", ISSUER, SUB, parent_name="发行人", subsidiary_name="子公司", relation="controlled"
        ),
        fact(
            "officer",
            P1,
            ISSUER,
            person_name="甲",
            company_name="发行人",
            positions=["director"],
            position_text="董事",
        ),
        fact(
            "officer",
            P2,
            SUB,
            person_name="乙",
            company_name="子公司",
            positions=["director"],
            position_text="董事",
        ),
        fact(
            "officer",
            P3,
            CUSTOMER,
            person_name="丙",
            company_name="客户",
            positions=["director"],
            position_text="董事",
        ),
    ]
    sets = sets_for(facts)

    assert sets.officers == frozenset({P1, P2})
    assert sets.subsidiaries == frozenset({SUB})
    assert sets.issuer == frozenset({ISSUER})
    assert P1 in sets.issuer_side
    assert P2 in sets.issuer_side


def test_customers_suppliers_and_counterparties() -> None:
    facts = [
        fact(
            "top_customer",
            ISSUER,
            CUSTOMER,
            counterparty_name="客户",
            year=2024,
            amount={},
            is_natural_person=False,
        ),
        fact(
            "top_supplier",
            ISSUER,
            SUPPLIER,
            counterparty_name="供应商",
            year=2023,
            amount={},
            is_natural_person=False,
        ),
    ]
    sets = sets_for(facts)

    assert sets.customers == frozenset({CUSTOMER})
    assert sets.suppliers == frozenset({SUPPLIER})
    assert sets.counterparties == frozenset({CUSTOMER, SUPPLIER})


def test_disclosed_related_parties() -> None:
    facts = [
        fact(
            "disclosed_related_party",
            DISCLOSED,
            ISSUER,
            party_name="关联方",
            party_type="company",
            relation_category="shareholder_5pct",
            relation_text="测试",
        )
    ]
    sets = sets_for(facts)
    assert sets.disclosed_related_parties == frozenset({DISCLOSED})


def test_controlled_by_controller_follows_holds_above_half_and_controls_for_three_hops() -> None:
    facts = [
        fact(
            "disclosed_related_party",
            CONTROLLER,
            ISSUER,
            party_name="实控人",
            party_type="company",
            relation_category="actual_controller",
            relation_text="测试",
        )
    ]
    graph = FakeGraph(
        [
            edge(CONTROLLER, C1, "HOLDS", "0.60", key="1"),
            edge(CONTROLLER, C2, "CONTROLS", key="2"),
            edge(CONTROLLER, HALF, "HOLDS", "0.50", key="3"),
            edge(C1, C3, "HOLDS", "0.70", key="4"),
            edge(C3, C4, "HOLDS", "0.90", key="5"),
            edge(C4, C5, "HOLDS", "0.90", key="6"),
        ]
    )
    sets = sets_for(facts, graph)

    assert sets.controlled_by_controller == frozenset({C1, C2, C3, C4})
    assert HALF not in sets.controlled_by_controller
    assert C5 not in sets.controlled_by_controller
    assert sets.issuer_side == frozenset({ISSUER}) | sets.controlled_by_controller


def test_controller_cycle_does_not_loop() -> None:
    facts = [
        fact(
            "disclosed_related_party",
            CONTROLLER,
            ISSUER,
            party_name="实控人",
            party_type="company",
            relation_category="actual_controller",
            relation_text="测试",
        )
    ]
    graph = FakeGraph(
        [
            edge(CONTROLLER, C1, "CONTROLS", key="1"),
            edge(C1, CONTROLLER, "CONTROLS", key="2"),
        ]
    )
    sets = sets_for(facts, graph)
    assert C1 in sets.controlled_by_controller


def test_entity_set_lookup_rejects_unknown_names() -> None:
    sets = sets_for([])
    with pytest.raises(KeyError):
        sets.get("no_such_set")
