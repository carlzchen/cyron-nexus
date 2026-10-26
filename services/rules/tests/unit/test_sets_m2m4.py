"""M2–M4 entity sets and read ports (T37, planning/plan-m2m4.md#3 实体集合)."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, date, datetime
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
from nexus_rules.service.sets import (
    BankTxnView,
    FactIndex,
    RegistryFactView,
    effective_shares,
    months_before,
    working_days_between,
)

TODAY = date(2026, 10, 27)

ISSUER = UUID(int=1)
A = UUID(int=2)  # 12% direct holder
B = UUID(int=3)  # 6% direct holder (below the substantial threshold)
C = UUID(int=4)  # 60% -> 50% = 30% indirect
SUB = UUID(int=5)
CURRENT_DIRECTOR = UUID(int=6)
LEFT_RECENTLY = UUID(int=7)
LEFT_LONG_AGO = UUID(int=8)
FUTURE_DIRECTOR = UUID(int=9)
HOLDCO = UUID(int=10)
SECOND_TIER = UUID(int=11)
NEAR_MISS = UUID(int=12)
CORNERSTONE = UUID(int=13)
UNDERWRITER = UUID(int=14)
CONTRACT_PARTY = UUID(int=15)
VISIT_PARTY = UUID(int=16)
CUSTOMER = UUID(int=17)


class FakeFacts:
    """FactsPort with optional registry/bank layers (M1 adapters implement only ``facts``)."""

    def __init__(
        self,
        issuer: UUID,
        facts: Iterable[FactView],
        *,
        registry: Iterable[RegistryFactView] = (),
        bank: Iterable[BankTxnView] = (),
        with_registry: bool = True,
    ) -> None:
        self._issuer = issuer
        self._facts = list(facts)
        self._registry = list(registry)
        self._bank = list(bank)
        if with_registry:
            self.registry_facts = self._registry_facts  # type: ignore[method-assign]
            self.bank_transactions = self._bank_transactions  # type: ignore[method-assign]

    def facts(self, kind: str) -> list[FactView]:
        return [fact for fact in self._facts if fact.kind == kind]

    def issuer_entity_id(self) -> UUID:
        return self._issuer

    def _registry_facts(self, fact_kind: str) -> list[RegistryFactView]:
        return [row for row in self._registry if row.fact_kind == fact_kind]

    def _bank_transactions(self) -> list[BankTxnView]:
        return list(self._bank)


class FakeGraph:
    def __init__(self, edges: Iterable[GraphEdge] = (), nodes: Iterable[GraphNode] = ()) -> None:
        self._edges = list(edges)
        self._nodes = {node.id: node for node in nodes}

    def neighbors(self, query: NeighborQuery) -> NeighborResult:
        ids = set(query.entity_ids)
        allowed = {str(item.root) for item in query.rel_types} if query.rel_types is not None else None
        edges = [
            item
            for item in self._edges
            if (item.src in ids or item.dst in ids)
            and (allowed is None or str(item.rel_type.root) in allowed)
        ]
        node_ids = set(ids) | {item.src for item in edges} | {item.dst for item in edges}
        return NeighborResult(
            edges=edges,
            nodes=[self._node(entity_id) for entity_id in node_ids],
            backend=GraphBackend.model_validate("pg_snapshot"),
        )

    def _node(self, entity_id: UUID) -> GraphNode:
        return self._nodes.get(
            entity_id,
            GraphNode(
                id=entity_id,
                kind=EntityKind.model_validate("company"),
                name=str(entity_id),
                is_issuer=entity_id == ISSUER,
                is_private=False,
            ),
        )


def edge(src: UUID, dst: UUID, rel: str, ratio: str | None = None, key: str = "0") -> GraphEdge:
    return GraphEdge(
        edge_key=key.zfill(64),
        rel_type=RelType.model_validate(rel),
        src=src,
        dst=dst,
        strength=EdgeStrength.model_validate("strong"),
        provider=Provider.model_validate("document"),
        as_of=None,
        props={"ratio": ratio} if ratio is not None else {},
    )


def fact(
    kind: str,
    subject_id: UUID | None,
    object_id: UUID | None,
    verify: str = "verified",
    **payload: Any,
) -> FactView:
    return FactView(
        kind=kind, payload=payload, subject_id=subject_id, object_id=object_id, verify_status=verify
    )


def holder(person: UUID, held: UUID = ISSUER, ratio: str | None = "0.20", **extra: Any) -> FactView:
    payload: dict[str, Any] = {
        "holder_name": "持有人",
        "holder_type": "natural_person",
        "company_name": "被持股公司",
    }
    if ratio is not None:
        payload["ratio"] = {"value": ratio}
    payload.update(extra)
    return fact("shareholder", person, held, **payload)


def officer(
    person: UUID,
    *,
    term_end: str | None = None,
    term_start: str | None = None,
    resume: str | None = None,
    positions: list[str] | None = None,
    name: str = "董监高",
) -> FactView:
    payload: dict[str, Any] = {
        "person_name": name,
        "company_name": "发行人甲股份有限公司",
        "positions": positions or ["director"],
        "position_text": "董事",
    }
    if term_end is not None:
        payload["term_end"] = term_end
    if term_start is not None:
        payload["term_start"] = term_start
    if resume is not None:
        payload["resume_snippet"] = resume
    return fact("officer", person, ISSUER, **payload)


def registry(fact_kind: str, entity: UUID, **payload: Any) -> RegistryFactView:
    return RegistryFactView(fact_kind=fact_kind, payload=payload, entity_id=entity, provider="qcc_mcp")


def sets_for(
    facts: list[FactView],
    graph: FakeGraph | None = None,
    thresholds: dict[str, Any] | None = None,
    *,
    registry_rows: Iterable[RegistryFactView] = (),
    bank: Iterable[BankTxnView] = (),
) -> Any:
    port = FakeFacts(ISSUER, facts, registry=registry_rows, bank=bank)
    return build_entity_sets(port, graph or FakeGraph(), thresholds, today=TODAY)


# --------------------------------------------------------------------------- substantial_shareholders


def test_substantial_shareholders_threshold() -> None:
    """A 12% holder counts, a 6% holder does not, an indirect 30% chain does."""
    facts = [
        holder(A, ratio="0.12"),
        holder(B, ratio="0.06"),
        holder(C, ISSUER, "0.60"),
        holder(A, C, "0.50"),  # A -> C -> issuer = 0.12 + 0.30 (only the max known path is kept)
    ]
    sets = sets_for(facts)

    assert A in sets.substantial_shareholders
    assert C in sets.substantial_shareholders
    assert B not in sets.substantial_shareholders
    # the ratio used by HK-02/§4 comes from the multiplied chain
    assert effective_shares(FactIndex(FakeFacts(ISSUER, facts)), ISSUER)[C] == Decimal("0.60")


def test_substantial_shareholders_respects_the_rule_set_threshold() -> None:
    facts = [holder(A, ratio="0.08"), holder(B, ratio="0.12")]
    sets = sets_for(facts, thresholds={"substantial_shareholder_ratio": "0.15"})

    assert A not in sets.substantial_shareholders
    assert B not in sets.substantial_shareholders


def test_shareholder_without_ratio_is_not_a_substantial_shareholder() -> None:
    sets = sets_for([holder(A, ratio=None)])

    assert A in sets.shareholders  # unknown ratio is kept for issuer_side
    assert A not in sets.substantial_shareholders  # but HK-02 needs a known ≥ 10%


# --------------------------------------------------------------------------- connected_persons / former_officers


def test_connected_persons_include_former_within_12m() -> None:
    facts = [
        holder(A, ratio="0.15"),
        officer(CURRENT_DIRECTOR),
        officer(LEFT_RECENTLY, term_end="2026-05-31"),
        officer(LEFT_LONG_AGO, term_end="2024-01-31"),
        officer(FUTURE_DIRECTOR, term_start="2027-01-01"),
    ]
    sets = sets_for(facts)

    assert CURRENT_DIRECTOR in sets.connected_persons
    assert LEFT_RECENTLY in sets.connected_persons  # left 2026-05-31, within 12 months of TODAY
    assert LEFT_LONG_AGO not in sets.connected_persons
    assert FUTURE_DIRECTOR not in sets.connected_persons
    assert A in sets.connected_persons  # substantial shareholder


def test_former_officers_use_the_years_lookback_and_the_resume_hint() -> None:
    facts = [
        officer(LEFT_RECENTLY, term_end="2023-07-01"),
        officer(LEFT_LONG_AGO, term_end="2019-07-01"),
        officer(CURRENT_DIRECTOR, resume="曾任某公司董事，2025 年离任"),
        officer(FUTURE_DIRECTOR, term_start="2027-01-01"),
    ]
    sets = sets_for(facts)

    assert LEFT_RECENTLY in sets.former_officers  # within 5 years
    assert LEFT_LONG_AGO not in sets.former_officers  # 7 years ago
    assert CURRENT_DIRECTOR in sets.former_officers  # resume says 曾任/离任
    assert FUTURE_DIRECTOR not in sets.former_officers


def test_controlled_companies_follow_holds_and_controls_for_two_hops() -> None:
    facts = [officer(CURRENT_DIRECTOR)]
    graph = FakeGraph(
        [
            edge(CURRENT_DIRECTOR, HOLDCO, "HOLDS", "0.35", key="1"),
            edge(HOLDCO, SECOND_TIER, "HOLDS", "0.60", key="2"),
            edge(CURRENT_DIRECTOR, NEAR_MISS, "HOLDS", "0.29", key="3"),
        ]
    )
    sets = sets_for(facts, graph)

    assert HOLDCO in sets.controlled_companies
    assert SECOND_TIER in sets.controlled_companies
    assert NEAR_MISS not in sets.controlled_companies


# --------------------------------------------------------------------------- HK / cornerstone / private sets


def test_cornerstone_investors_and_underwriters_build_the_hk_sets() -> None:
    facts = [
        holder(A, ratio="0.12"),
        fact("cornerstone_investor", CORNERSTONE, ISSUER, investor_name="基石一号"),
        fact("underwriter", UNDERWRITER, ISSUER, institution_name="保荐人", role="sponsor"),
    ]
    sets = sets_for(facts)

    assert sets.cornerstone_investors == frozenset({CORNERSTONE})
    assert sets.underwriters == frozenset({UNDERWRITER})
    assert sets.underwriters <= sets.cornerstone_counterparties
    assert ISSUER in sets.cornerstone_counterparties
    assert A in sets.cornerstone_counterparties


def test_contract_visit_and_ubo_target_sets() -> None:
    facts = [
        fact(
            "contract_term",
            ISSUER,
            CONTRACT_PARTY,
            counterparty_name="合同方",
            **{"subject": "钢材"},
        ),
        fact("visit_record", VISIT_PARTY, None, visited_on="2026-01-01", interviewee_name="张伟"),
    ]
    sets = sets_for(facts)

    assert sets.contract_counterparties == frozenset({CONTRACT_PARTY})
    assert sets.visit_subjects == frozenset({VISIT_PARTY})
    assert sets.ubo_targets == frozenset({ISSUER})
    assert sets.get("substantial_shareholders") == frozenset()
    assert sets.get("visit_subjects") == frozenset({VISIT_PARTY})


def test_unverified_facts_never_enter_the_new_sets() -> None:
    facts = [
        holder(A, ratio="0.20", verify="unverified"),
        fact(
            "underwriter", UNDERWRITER, ISSUER, verify="unverified", institution_name="保荐人", role="sponsor"
        ),
    ]
    sets = sets_for(facts)

    assert sets.substantial_shareholders == frozenset()
    assert sets.connected_persons == frozenset()
    assert sets.underwriters == frozenset()


def test_new_entity_set_names_are_resolvable_and_unknown_ones_rejected() -> None:
    sets = sets_for([])

    for name in (
        "substantial_shareholders",
        "connected_persons",
        "controlled_companies",
        "former_officers",
        "cornerstone_investors",
        "underwriters",
        "contract_counterparties",
        "visit_subjects",
    ):
        assert sets.get(name) == frozenset()
    assert sets.get("cornerstone_counterparties") == frozenset({ISSUER})
    assert sets.get("ubo_targets") == frozenset({ISSUER})
    with pytest.raises(KeyError):
        sets.get("no_such_set")


# --------------------------------------------------------------------------- FactIndex ports


def test_registry_facts_are_served_through_the_optional_port() -> None:
    index = FactIndex(
        FakeFacts(ISSUER, [], registry=[registry("basic", CUSTOMER, name="客户丁", status="active")])
    )

    assert index.has_verified("registry:basic")
    assert not index.has_verified("registry:change_record")
    assert index.registry_for("basic", CUSTOMER)[0].payload["status"] == "active"
    assert index.registry("basic")[0].provider == "qcc_mcp"


def test_registry_kinds_fall_back_to_the_facts_port() -> None:
    """M1 adapters have no ``registry_facts``: the kind is simply missing (→ data_insufficient)."""
    index = FactIndex(FakeFacts(ISSUER, [], with_registry=False))

    assert index.registry("basic") == ()
    assert not index.has_verified("registry:basic")


def test_bank_transactions_are_served_through_the_optional_port() -> None:
    txn = BankTxnView(
        id=UUID(int=90),
        txn_at=datetime(2026, 1, 2, tzinfo=UTC),
        amount="500000.00",
        direction="out",
        counterparty_name="供应商A",
        counterparty_entity_id=CUSTOMER,
    )
    index = FactIndex(FakeFacts(ISSUER, [], bank=[txn]))

    assert index.has_verified("bank_transactions")
    assert index.transactions()[0].amount_value == Decimal("500000")
    assert index.transactions()[0].counterparty_key == f"entity:{CUSTOMER}"
    assert FactIndex(FakeFacts(ISSUER, [], with_registry=False)).has_verified("bank_transactions") is False


# --------------------------------------------------------------------------- date helpers


def test_months_before_clamps_to_month_end() -> None:
    assert months_before(date(2026, 3, 31), 1) == date(2026, 2, 28)
    assert months_before(date(2026, 10, 27), 12) == date(2025, 10, 27)


def test_working_days_between_skips_weekends() -> None:
    # 2026-01-02 (Fri) → 2026-01-06 (Tue): only Monday 2026-01-05 counts.
    assert working_days_between(date(2026, 1, 2), date(2026, 1, 6)) == 1
    assert working_days_between(date(2026, 1, 2), date(2026, 1, 3)) == 0
