"""T57 unit tests: ``nexus_rules.service.ubo_engine`` (KYB-01～03 policy, cycles, degradation).

The graph service is faked at the ``UboGraphPort`` boundary; facts are in-memory. No database or
container is involved (integration coverage lives in ``tests/integration/test_ubo_api.py``).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from nexus_common.errors import NexusError
from nexus_contracts.generated.internal import (
    GraphBackend,
    UboGraphResult,
    UboOwner,
    UboQuery,
)
from nexus_rules.service import FactView, RuleSet, load_ruleset
from nexus_rules.service.ubo_engine import compute, decimal_str

REPO = Path(__file__).resolve().parents[4]
KYB_UBO = REPO / "contracts/rulesets/kyb_ubo.yaml"

ISSUER = UUID("11111111-1111-1111-1111-111111111111")
PERSON_A = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
PERSON_B = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
PERSON_C = UUID("cccccccc-cccc-cccc-cccc-cccccccccccc")
PERSON_D = UUID("dddddddd-dddd-dddd-dddd-dddddddddddd")
OFFICER = UUID("eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee")


@dataclass(frozen=True)
class FakeProject:
    scenario: str = "kyb"
    issuer_entity_id: UUID | None = ISSUER


class FakeFacts:
    def __init__(self, issuer: UUID, facts: Iterable[FactView] = ()) -> None:
        self._issuer = issuer
        self._facts = list(facts)

    def facts(self, kind: str) -> list[FactView]:
        return [fact for fact in self._facts if fact.kind == kind]

    def issuer_entity_id(self) -> UUID:
        return self._issuer

    def registry_facts(self, fact_kind: str) -> list[Any]:
        return []

    def bank_transactions(self) -> list[Any]:
        return []


class FakeGraph:
    def __init__(
        self,
        result: UboGraphResult,
        *,
        backend: str = "neo4j",
        degraded_level: int | None = None,
    ) -> None:
        self._result = result
        self._backend = GraphBackend.model_validate(backend)
        self._degraded_level = 3 if backend == "pg_snapshot" else 0
        if degraded_level is not None:
            self._degraded_level = degraded_level
        self.queries: list[UboQuery] = []

    @property
    def backend(self) -> GraphBackend:
        return self._backend

    @property
    def degraded_level(self) -> int:
        return self._degraded_level

    def compute_ubo(self, query: UboQuery) -> UboGraphResult:
        self.queries.append(query)
        return self._result


def ruleset() -> RuleSet:
    return load_ruleset(KYB_UBO.read_text(encoding="utf-8"))


def owner(
    person: UUID | None,
    name: str,
    ratio: str,
    *,
    edge_key: str | None = None,
    incomplete: bool = False,
) -> UboOwner:
    path: list[dict[str, Any]] = []
    if edge_key is not None:
        path.append({"edge_key": edge_key, "rel_type": "HOLDS", "ratio": ratio})
    return UboOwner(
        person_entity_id=person,
        person_name=name,
        ratio=ratio,
        path=path,
        incomplete=incomplete,
    )


def ubo_result(
    *owners: UboOwner,
    incomplete: bool = False,
    cycles: bool = False,
    layers: Mapping[str, int] | None = None,
) -> UboGraphResult:
    return UboGraphResult(
        root_entity_id=ISSUER,
        owners=list(owners),
        incomplete=incomplete,
        cycles_truncated=cycles,
        # ``layers={}`` is a meaningful case (no ownership edges walked); only None means "default".
        layers=dict(layers) if layers is not None else {"document": 1},
    )


def fact(
    kind: str,
    subject: UUID | None,
    obj: UUID | None,
    payload: Mapping[str, Any],
) -> FactView:
    return FactView(kind=kind, payload=payload, subject_id=subject, object_id=obj)


# --------------------------------------------------------------------------- AC1


def test_ac1_sums_paths_and_keeps_only_persons_at_or_above_25_percent() -> None:
    """A: 甲 26% directly; 乙 10% + 15% via two paths; 丙 5% is not a UBO."""
    graph = FakeGraph(
        ubo_result(
            owner(PERSON_A, "甲", "0.26", edge_key="a" * 64),
            owner(PERSON_B, "乙", "0.10", edge_key="b" * 64),
            owner(PERSON_B, "乙", "0.15", edge_key="c" * 64),
            owner(PERSON_C, "丙", "0.05", edge_key="d" * 64),
        )
    )

    result = compute(FakeProject(), ISSUER, ruleset(), facts=FakeFacts(ISSUER), graph=graph)

    assert [row.person_entity_id for row in result.owners] == [PERSON_A, PERSON_B]
    assert [row.control_type for row in result.owners] == ["equity_25", "equity_25"]
    assert [row.as_json()["ratio"] for row in result.owners] == ["0.26", "0.25"]
    assert all(row.incomplete is False for row in result.owners)
    assert result.incomplete is False
    assert result.cycles_truncated is False
    # Graph layers become rule-run coverage.
    assert [item.layers for item in result.coverage if item.rule_id == "KYB-01"] == [{"document": 1}]


def test_edge_case_exactly_25_percent_is_included() -> None:
    graph = FakeGraph(ubo_result(owner(PERSON_A, "甲", "0.250000", edge_key="a" * 64)))

    result = compute(FakeProject(), ISSUER, ruleset(), facts=FakeFacts(ISSUER), graph=graph)

    assert [row.person_entity_id for row in result.owners] == [PERSON_A]
    assert result.owners[0].ratio == Decimal("0.25")
    assert result.owners[0].as_json()["ratio"] == "0.25"


def test_edge_case_same_name_different_person_entities_are_not_merged() -> None:
    """Two rows named 张三 must stay separate; neither reaches 25% on its own."""
    graph = FakeGraph(
        ubo_result(
            owner(PERSON_A, "张三", "0.10", edge_key="a" * 64),
            owner(PERSON_D, "张三", "0.20", edge_key="d" * 64),
        )
    )

    result = compute(FakeProject(), ISSUER, ruleset(), facts=FakeFacts(ISSUER), graph=graph)

    assert result.owners == ()


# --------------------------------------------------------------------------- AC2


def test_ac2_control_arrangement_is_a_ubo_even_below_25_percent() -> None:
    control = fact(
        "control_arrangement",
        ISSUER,
        PERSON_C,
        {
            "controller_name": "受托表决人丙",
            "control_type": "voting_proxy",
            "company_name": "发行人甲",
            "basis_text": "表决权委托",
        },
    )
    graph = FakeGraph(ubo_result(owner(PERSON_C, "丙", "0.10", edge_key="c" * 64)))

    result = compute(
        FakeProject(),
        ISSUER,
        ruleset(),
        facts=FakeFacts(ISSUER, [control]),
        graph=graph,
    )

    assert [(row.person_entity_id, row.control_type) for row in result.owners] == [(PERSON_C, "voting_proxy")]
    assert result.owners[0].ratio == Decimal("0.10")
    assert result.owners[0].person_name == "受托表决人丙"


# --------------------------------------------------------------------------- AC3


def test_ac3_missing_chain_without_owners_falls_back_to_senior_management() -> None:
    officers = [
        fact(
            "officer",
            OFFICER,
            ISSUER,
            {"person_name": "高管甲", "positions": ["ceo"], "position_text": "首席执行官"},
        )
    ]
    graph = FakeGraph(ubo_result(incomplete=True))

    result = compute(
        FakeProject(),
        ISSUER,
        ruleset(),
        facts=FakeFacts(ISSUER, officers),
        graph=graph,
    )

    assert result.incomplete is True
    assert [row.control_type for row in result.owners] == ["senior_management_fallback"]
    assert result.owners[0].person_entity_id == OFFICER
    assert "待客户提供" in (result.owners[0].missing_note or "")
    assert result.owners[0].incomplete is True
    assert {item.rule_id for item in result.coverage} == {"KYB-01", "KYB-02", "KYB-03"}
    fallback_coverage = next(item for item in result.coverage if item.rule_id == "KYB-03")
    assert fallback_coverage.hits == 1


# --------------------------------------------------------------------------- AC4


def test_ac4_cycle_is_flagged_and_duplicate_path_is_not_summed_twice() -> None:
    duplicate = owner(PERSON_A, "甲", "0.30", edge_key="a" * 64)
    graph = FakeGraph(ubo_result(duplicate, duplicate, cycles=True))

    result = compute(FakeProject(), ISSUER, ruleset(), facts=FakeFacts(ISSUER), graph=graph)

    assert result.cycles_truncated is True
    assert len(result.owners) == 1
    assert result.owners[0].ratio == Decimal("0.30")


def test_equity_approximation_note_is_present_when_cycles_exist() -> None:
    """The cycle is surfaced on the run result; the ratio stays the truncated value."""
    graph = FakeGraph(ubo_result(owner(PERSON_A, "甲", "0.40", edge_key="a" * 64), cycles=True))

    result = compute(FakeProject(), ISSUER, ruleset(), facts=FakeFacts(ISSUER), graph=graph)

    assert result.cycles_truncated is True
    assert result.owners[0].as_json()["ratio"] == "0.4"


# --------------------------------------------------------------------------- edge cases


def test_edge_pg_snapshot_degrades_to_level_3_and_caps_hops_at_two() -> None:
    graph = FakeGraph(
        ubo_result(owner(PERSON_A, "甲", "0.26", edge_key="a" * 64)),
        backend="pg_snapshot",
    )

    result = compute(FakeProject(), ISSUER, ruleset(), facts=FakeFacts(ISSUER), graph=graph)

    assert result.degraded_level == 3
    assert graph.queries
    assert all(query.max_hops == 2 for query in graph.queries)


def test_edge_non_kyb_project_is_rejected_with_422() -> None:
    graph = FakeGraph(ubo_result())

    with pytest.raises(NexusError) as excinfo:
        compute(
            FakeProject(scenario="cn_ipo"),
            ISSUER,
            ruleset(),
            facts=FakeFacts(ISSUER),
            graph=graph,
        )

    assert excinfo.value.code == "VALIDATION_ERROR"
    assert excinfo.value.status == 422
    assert graph.queries == []


def test_decimal_str_keeps_decimal_notation() -> None:
    assert decimal_str(Decimal("0.250000")) == "0.25"
    assert decimal_str(Decimal("1.000000")) == "1"
    assert decimal_str(Decimal("0")) == "0"


def test_rule_ids_subset_limits_the_output_rows() -> None:
    graph = FakeGraph(ubo_result(owner(PERSON_A, "甲", "0.26", edge_key=uuid4().hex * 2)))

    result = compute(
        FakeProject(),
        ISSUER,
        ruleset(),
        facts=FakeFacts(ISSUER),
        graph=graph,
        rule_ids=["KYB-02"],
    )

    assert result.owners == ()
    assert [item.rule_id for item in result.coverage] == ["KYB-02"]


# ------------------------------------------------------- coverage: no data vs. no hit (T105)


def test_coverage_marks_data_insufficient_without_ownership_or_officer_facts() -> None:
    """Zero ownership edges and no control/officer facts: every KYB rule reports missing data.

    This is the Tianyancha-free-plan case: the UBO projection is empty *because no data was
    available*. Reporting ``targets_with_data=1, data_insufficient=0`` would present it as a clean
    "checked, no UBO" result, which is exactly what T105 forbids.
    """
    graph = FakeGraph(ubo_result(layers={}))

    result = compute(FakeProject(), ISSUER, ruleset(), facts=FakeFacts(ISSUER), graph=graph)

    assert result.owners == ()
    coverage = {item.rule_id: item for item in result.coverage}
    assert set(coverage) == {"KYB-01", "KYB-02", "KYB-03"}
    for rule_id, item in coverage.items():
        assert item.targets_with_data == 0, rule_id
        assert item.data_insufficient == 1, rule_id
        assert item.hits == 0, rule_id
        assert item.layers == {}, rule_id


def test_coverage_keeps_data_present_when_shareholders_exist_below_threshold() -> None:
    """Edges were read and someone held 10%: a real no-hit, not missing data."""
    graph = FakeGraph(ubo_result(owner(PERSON_A, "甲", "0.10", edge_key="a" * 64)))

    result = compute(FakeProject(), ISSUER, ruleset(), facts=FakeFacts(ISSUER), graph=graph)

    equity = next(item for item in result.coverage if item.rule_id == "KYB-01")
    assert result.owners == ()
    assert equity.targets_with_data == 1
    assert equity.data_insufficient == 0
    assert equity.hits == 0


def test_coverage_counts_control_evidence_even_when_the_person_is_an_equity_owner() -> None:
    """A controller already listed under KYB-01 is deduped from the rows but still proves data."""
    control = fact(
        "control_arrangement",
        ISSUER,
        PERSON_A,
        {"controller_name": "甲", "control_type": "voting_proxy", "company_name": "发行人甲"},
    )
    graph = FakeGraph(ubo_result(owner(PERSON_A, "甲", "0.30", edge_key="a" * 64)))

    result = compute(
        FakeProject(),
        ISSUER,
        ruleset(),
        facts=FakeFacts(ISSUER, [control]),
        graph=graph,
    )

    assert [row.control_type for row in result.owners] == ["equity_25"]
    control_coverage = next(item for item in result.coverage if item.rule_id == "KYB-02")
    assert control_coverage.targets_with_data == 1
    assert control_coverage.data_insufficient == 0
    assert control_coverage.hits == 0
