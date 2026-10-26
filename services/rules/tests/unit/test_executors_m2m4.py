"""M2–M4 executors (T37): HK-01～05, CN-05～07, PV-01～07, KYB-01～03.

Every acceptance criterion of T37 has a "hit + non-hit" minimal graph here; the rule sets are the
real ``contracts/rulesets/*.yaml`` files, the ports are in-memory fakes.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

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
    UboGraphResult,
    UboOwner,
    UboQuery,
)
from nexus_rules.service import EngineResult, FactView, Rule, RuleSet, load_ruleset, run_ruleset
from nexus_rules.service.executors import ExecContext, addresses_match, execute, normalize_address
from nexus_rules.service.sets import BankTxnView, FactIndex, RegistryFactView, compute_entity_sets

REPO = Path(__file__).resolve().parents[4]
CN_IPO = REPO / "contracts/rulesets/cn_ipo.yaml"
CN_PRIVATE = REPO / "contracts/rulesets/cn_private.yaml"
HK_14A = REPO / "contracts/rulesets/hk_14a.yaml"
KYB_UBO = REPO / "contracts/rulesets/kyb_ubo.yaml"

TODAY = date.today()

ISSUER = UUID(int=1)
CUSTOMER = UUID(int=2)
SUPPLIER = UUID(int=3)

# CN-05/06/07 fixtures
DEREGISTERED = UUID(int=20)
NEWCO = UUID(int=21)
EMPLOYER = UUID(int=22)
FORMER_EMPLOYEE = UUID(int=23)

# HK-14A fixtures
DIRECTOR = UUID(int=30)
SHAREHOLDER = UUID(int=31)
HOLDCO = UUID(int=32)
SUBSIDIARY = UUID(int=33)
PLAIN_CUSTOMER = UUID(int=34)

# cn_private fixtures
RELATED = UUID(int=40)
SUPPLIER_A = UUID(int=41)
UNKNOWN = UUID(int=42)
PERSONAL_CUSTOMER = UUID(int=43)
PERIOD_END_CUSTOMER = UUID(int=44)
INTERNAL_COUNTERPARTY = UUID(int=45)
CONTRACT_A = UUID(int=50)
CONTRACT_B = UUID(int=51)
CONTRACT_C = UUID(int=52)
CONTRACT_D = UUID(int=53)
CONTRACT_OUTLIER = UUID(int=54)
VISIT_PARTY = UUID(int=55)
ADDRESS_ENTITY = UUID(int=56)

# KYB fixtures
P_MAJOR = UUID(int=60)
P_MINOR = UUID(int=61)
P_TWO_PATHS = UUID(int=62)
P_CONTROL = UUID(int=63)
P_PROXY = UUID(int=64)
P_CONCERT = UUID(int=65)
P_CEO = UUID(int=66)
P_SECRETARY = UUID(int=67)


# --------------------------------------------------------------------------- fakes


class FakeFacts:
    def __init__(
        self,
        issuer: UUID,
        facts: Iterable[FactView] = (),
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
    """Undirected BFS over an in-memory edge list + a canned ``compute_ubo`` answer."""

    def __init__(
        self,
        nodes: Iterable[GraphNode] = (),
        edges: Iterable[GraphEdge] = (),
        ubo: UboGraphResult | Mapping[UUID, UboGraphResult] | None = None,
    ) -> None:
        self._nodes = {item.id: item for item in nodes}
        self._edges = list(edges)
        self._ubo = ubo
        self.ubo_calls: list[UboQuery] = []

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

    def _ref(self, entity_id: UUID) -> EntityRef:
        item = self._node(entity_id)
        return EntityRef(id=item.id, kind=item.kind, name=item.name, uscc=item.uscc)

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

    def _allowed(self, item: GraphEdge, query: PathQuery) -> bool:
        rel = str(item.rel_type.root)
        if not query.include_weak and rel in {"SAME_ADDRESS", "SAME_CONTACT"}:
            return False
        if query.rel_types is not None:
            return rel in {str(allowed.root) for allowed in query.rel_types}
        return True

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
            paths=paths, backend=GraphBackend.model_validate("pg_snapshot"), truncated=False
        )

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

    def compute_ubo(self, query: UboQuery) -> UboGraphResult:
        self.ubo_calls.append(query)
        if isinstance(self._ubo, Mapping):
            return self._ubo[query.root_entity_id]
        if self._ubo is not None:
            return self._ubo
        return UboGraphResult(
            root_entity_id=query.root_entity_id,
            owners=[],
            incomplete=False,
            cycles_truncated=False,
            layers={"akshare": 1},
        )


def node(entity_id: UUID, name: str, kind: str = "company") -> GraphNode:
    return GraphNode(
        id=entity_id,
        kind=EntityKind.model_validate(kind),
        name=name,
        is_issuer=entity_id == ISSUER,
        is_private=False,
    )


def edge(
    src: UUID, dst: UUID, rel: str, *, ratio: str | None = None, provider: str = "document"
) -> GraphEdge:
    props: dict[str, Any] = {"ratio": ratio} if ratio is not None else {}
    return GraphEdge(
        edge_key=uuid4().hex * 2,
        rel_type=RelType.model_validate(rel),
        src=src,
        dst=dst,
        strength=EdgeStrength.model_validate("strong"),
        provider=Provider.model_validate(provider),
        as_of=None,
        props=props,
    )


def fact(
    kind: str,
    subject_id: UUID | None = None,
    object_id: UUID | None = None,
    **payload: Any,
) -> FactView:
    return FactView(kind=kind, payload=payload, subject_id=subject_id, object_id=object_id)


def top_customer(
    entity_id: UUID,
    name: str,
    *,
    year: int = 2024,
    share: str | None = "0.10",
    is_natural_person: bool = False,
) -> FactView:
    payload: dict[str, Any] = {
        "counterparty_name": name,
        "year": year,
        "amount": {"value": "1000000.00", "currency": "CNY", "unit_text": "万元"},
        "is_natural_person": is_natural_person,
    }
    if share is not None:
        payload["share"] = {"value": share}
    return fact("top_customer", ISSUER, entity_id, **payload)


def top_supplier(entity_id: UUID, name: str, *, year: int = 2024, share: str | None = "0.10") -> FactView:
    payload: dict[str, Any] = {
        "counterparty_name": name,
        "year": year,
        "amount": {"value": "1000000.00", "currency": "CNY", "unit_text": "万元"},
        "is_natural_person": False,
    }
    if share is not None:
        payload["share"] = {"value": share}
    return fact("top_supplier", ISSUER, entity_id, **payload)


def shareholder(entity_id: UUID, ratio: str, name: str = "股东") -> FactView:
    return fact(
        "shareholder",
        entity_id,
        ISSUER,
        holder_name=name,
        holder_type="company",
        company_name="发行人甲股份有限公司",
        ratio={"value": ratio},
        is_direct=True,
    )


def officer(person: UUID, name: str, **extra: Any) -> FactView:
    payload: dict[str, Any] = {
        "person_name": name,
        "company_name": "发行人甲股份有限公司",
        "positions": extra.pop("positions", ["director"]),
        "position_text": extra.pop("position_text", "董事"),
    }
    payload.update(extra)
    return fact("officer", person, ISSUER, **payload)


def registry(fact_kind: str, entity_id: UUID, **payload: Any) -> RegistryFactView:
    return RegistryFactView(fact_kind=fact_kind, payload=payload, entity_id=entity_id, provider="qcc_mcp")


def ruleset(path: Path) -> RuleSet:
    return load_ruleset(path.read_text(encoding="utf-8"))


def run(
    rule_set: RuleSet,
    facts: FakeFacts,
    graph: FakeGraph,
    rule_ids: Iterable[str] | None = None,
) -> EngineResult:
    return run_ruleset(rule_set, facts, graph, rule_ids=rule_ids)


def hits(result: EngineResult, rule_id: str) -> list[Any]:
    return [hit for hit in result.hits if hit.rule_id == rule_id]


def insufficient(result: EngineResult, rule_id: str) -> list[Any]:
    return [item for item in result.insufficient if item.rule_id == rule_id]


def coverage(result: EngineResult, rule_id: str) -> Any:
    return next(item for item in result.coverage if item.rule_id == rule_id)


def dedupe_key(hit: Any) -> str:
    return f"{hit.rule_id}:{hit.subject.id}:{hit.object.id}"


def custom_rule(rule_id: str, executor: str, params: Mapping[str, Any], *, severity: str = "medium") -> Rule:
    return Rule(
        id=rule_id,
        title="自定义测试规则",
        explanation="{object} {detail}（{subject}）",
        severity=severity,
        sac_refs=["5-12-14"],
        executor=executor,
        params=dict(params),
        requires_all=(),
    )


def context(facts: FakeFacts, graph: FakeGraph, *, today: date = TODAY) -> ExecContext:
    index = FactIndex(facts)
    issuer = facts.issuer_entity_id()
    sets = compute_entity_sets(index, graph, issuer, None, today=today)
    return ExecContext(index=index, graph=graph, sets=sets, issuer=issuer, thresholds={}, today=today)


# --------------------------------------------------------------------------- AC1: CN-05/06/07


def _cn_ipo_world() -> tuple[FakeFacts, FakeGraph]:
    three_months_ago = TODAY - timedelta(days=90)
    facts = [
        top_supplier(DEREGISTERED, "已注销关联方", year=TODAY.year),
        top_customer(NEWCO, "新客户", year=TODAY.year, share="0.08"),
        top_supplier(EMPLOYER, "前员工的公司", year=TODAY.year),
        officer(FORMER_EMPLOYEE, "前员工甲", term_end=(TODAY - timedelta(days=730)).isoformat()),
    ]
    registry_rows = [
        registry(
            "basic",
            DEREGISTERED,
            name="已注销关联方",
            status="deregistered",
            deregistered_on=three_months_ago.isoformat(),
        ),
        registry(
            "change_record",
            DEREGISTERED,
            records=[{"changed_on": three_months_ago.isoformat(), "item": "注销"}],
        ),
        registry(
            "basic",
            NEWCO,
            name="新客户",
            status="active",
            established_on=TODAY.replace(day=1).isoformat(),
        ),
    ]
    graph = FakeGraph(
        nodes=[
            node(ISSUER, "发行人甲股份有限公司"),
            node(DEREGISTERED, "已注销关联方"),
            node(NEWCO, "新客户"),
            node(EMPLOYER, "前员工的公司"),
            node(FORMER_EMPLOYEE, "前员工甲", "person"),
        ],
        edges=[edge(FORMER_EMPLOYEE, EMPLOYER, "HOLDS", ratio="0.30")],
    )
    return FakeFacts(ISSUER, facts, registry=registry_rows), graph


def test_cn_05_deregistered_with_later_transaction() -> None:
    """AC1: a counterparty deregistered in the lookback window that keeps trading hits CN-05."""
    rule_set = ruleset(CN_IPO)
    facts, graph = _cn_ipo_world()

    result = run(rule_set, facts, graph, ["CN-05"])
    found = hits(result, "CN-05")

    assert len(found) == 1
    hit = found[0]
    assert hit.subject.id == ISSUER
    assert hit.object.id == DEREGISTERED
    assert hit.severity == "high"
    assert "注销" in hit.detail
    assert dedupe_key(hit).startswith(f"CN-05:{ISSUER}:{DEREGISTERED}")
    assert len(dedupe_key(hit).split(":")) == 3
    assert coverage(result, "CN-05").hits == 1
    # coverage.layers counts the data providers actually used (工商数据 = qcc_mcp here)
    assert coverage(result, "CN-05").layers["qcc_mcp"] >= 1


def test_cn_05_not_hit_when_the_transaction_predates_the_change() -> None:
    rule_set = ruleset(CN_IPO)
    facts = [top_supplier(DEREGISTERED, "已注销关联方", year=TODAY.year - 2)]
    registry_rows = [
        registry(
            "basic",
            DEREGISTERED,
            name="已注销关联方",
            status="deregistered",
            deregistered_on=(TODAY - timedelta(days=30)).isoformat(),
        ),
        registry("change_record", DEREGISTERED, records=[]),
    ]

    result = run(
        rule_set,
        FakeFacts(ISSUER, facts, registry=registry_rows),
        FakeGraph(nodes=[node(DEREGISTERED, "已注销关联方")]),
        ["CN-05"],
    )

    assert hits(result, "CN-05") == []


def test_cn_05_without_registry_data_is_data_insufficient() -> None:
    """AC8 shape: no registry layer means data_insufficient, never "未发现"."""
    rule_set = ruleset(CN_IPO)
    facts = FakeFacts(ISSUER, [top_supplier(DEREGISTERED, "已注销关联方")], with_registry=False)

    result = run(rule_set, facts, FakeGraph(), ["CN-05"])

    flags = insufficient(result, "CN-05")
    assert len(flags) == 1
    assert "registry:basic" in flags[0].missing_requirements
    assert flags[0].dedupe_key == "CN-05:-:-"
    assert flags[0].severity == "info"


def test_cn_06_newly_established() -> None:
    """AC1: a company founded in the current month that is already a top-5 customer hits CN-06."""
    rule_set = ruleset(CN_IPO)
    facts, graph = _cn_ipo_world()

    result = run(rule_set, facts, graph, ["CN-06"])
    found = hits(result, "CN-06")

    assert len(found) == 1
    assert found[0].object.id == NEWCO
    assert found[0].subject.id == ISSUER
    assert found[0].severity == "medium"
    assert "成立于" in found[0].detail
    assert "8%" in found[0].detail


def test_cn_06_not_hit_for_an_older_company_or_a_tiny_share() -> None:
    rule_set = ruleset(CN_IPO)
    old = UUID(int=70)
    small = UUID(int=71)
    facts = [
        top_customer(old, "老客户", year=TODAY.year, share="0.20"),
        top_customer(small, "小客户", year=TODAY.year, share="0.02"),
    ]
    registry_rows = [
        registry("basic", old, name="老客户", status="active", established_on="2010-01-01"),
        registry(
            "basic", small, name="小客户", status="active", established_on=TODAY.replace(day=1).isoformat()
        ),
    ]

    result = run(
        rule_set,
        FakeFacts(ISSUER, facts, registry=registry_rows),
        FakeGraph(),
        ["CN-06"],
    )

    assert hits(result, "CN-06") == []


def test_cn_07_former_employee() -> None:
    """AC1: a former officer holding 30% of a supplier is one hit with subject = the person."""
    rule_set = ruleset(CN_IPO)
    facts, graph = _cn_ipo_world()

    result = run(rule_set, facts, graph, ["CN-07"])
    found = hits(result, "CN-07")

    assert len(found) == 1
    hit = found[0]
    assert hit.subject.id == FORMER_EMPLOYEE
    assert hit.object.id == EMPLOYER
    assert hit.severity == "high"
    assert "前员工甲" in hit.detail
    assert dedupe_key(hit) == f"CN-07:{FORMER_EMPLOYEE}:{EMPLOYER}"


def test_cn_07_not_hit_without_a_link_to_the_counterparty() -> None:
    rule_set = ruleset(CN_IPO)
    facts, _ = _cn_ipo_world()
    unrelated = FakeGraph(
        nodes=[node(ISSUER, "发行人甲股份有限公司"), node(FORMER_EMPLOYEE, "前员工甲", "person")],
        edges=[],
    )

    result = run(rule_set, FakeFacts(ISSUER, facts._facts, registry=facts._registry), unrelated, ["CN-07"])

    assert hits(result, "CN-07") == []


def test_cn_05_06_07_each_hit_once_in_a_combined_run() -> None:
    rule_set = ruleset(CN_IPO)
    facts, graph = _cn_ipo_world()

    result = run(rule_set, facts, graph, ["CN-05", "CN-06", "CN-07"])

    assert len(hits(result, "CN-05")) == 1
    assert len(hits(result, "CN-06")) == 1
    assert len(hits(result, "CN-07")) == 1


# --------------------------------------------------------------------------- AC2: HK-01～05


def _hk_world() -> FakeFacts:
    facts = [
        officer(DIRECTOR, "董事甲"),
        shareholder(SHAREHOLDER, "0.12", name="主要股东乙"),
        fact(
            "subsidiary",
            ISSUER,
            SUBSIDIARY,
            parent_name="发行人甲股份有限公司",
            subsidiary_name="关连附属公司",
            relation="controlled",
        ),
        top_customer(DIRECTOR, "董事甲", year=2024),
        top_customer(SHAREHOLDER, "主要股东乙", year=2024),
        top_customer(HOLDCO, "受控公司丙", year=2024),
        top_customer(SUBSIDIARY, "关连附属公司", year=2024),
        top_customer(PLAIN_CUSTOMER, "普通客户丁", year=2024),
        # three of the four connected parties are already disclosed in the 关连交易 chapter
        fact(
            "connected_transaction",
            DIRECTOR,
            ISSUER,
            counterparty_name="董事甲",
            transaction_type="sale_of_goods",
            period_text="2024 年度",
        ),
        fact(
            "connected_transaction",
            SHAREHOLDER,
            ISSUER,
            counterparty_name="主要股东乙",
            transaction_type="services",
            period_text="2024 年",
        ),
        fact(
            "connected_transaction",
            SUBSIDIARY,
            ISSUER,
            counterparty_name="关连附属公司",
            transaction_type="lease",
            period_text="截至 2024 年 12 月 31 日止年度",
        ),
    ]
    return FakeFacts(ISSUER, facts)


def _hk_graph() -> FakeGraph:
    return FakeGraph(
        nodes=[
            node(ISSUER, "发行人甲股份有限公司"),
            node(DIRECTOR, "董事甲", "person"),
            node(SHAREHOLDER, "主要股东乙"),
            node(HOLDCO, "受控公司丙"),
            node(SUBSIDIARY, "关连附属公司"),
            node(PLAIN_CUSTOMER, "普通客户丁"),
        ],
        edges=[
            edge(DIRECTOR, ISSUER, "DIRECTOR_OF"),
            edge(SHAREHOLDER, ISSUER, "HOLDS", ratio="0.12"),
            edge(SHAREHOLDER, HOLDCO, "HOLDS", ratio="0.35"),
            edge(SHAREHOLDER, SUBSIDIARY, "HOLDS", ratio="0.15"),
        ],
    )


def test_hk_01_to_04_hit_only_their_own_category() -> None:
    """AC2: each 14A category flags exactly the counterparty of that category."""
    rule_set = ruleset(HK_14A)
    facts, graph = _hk_world(), _hk_graph()

    result = run(rule_set, facts, graph, ["HK-01", "HK-02", "HK-03", "HK-04"])

    hk01 = hits(result, "HK-01")
    hk02 = hits(result, "HK-02")
    hk03 = hits(result, "HK-03")
    hk04 = hits(result, "HK-04")
    assert [hit.object.id for hit in hk01] == [DIRECTOR]
    assert [hit.object.id for hit in hk02] == [SHAREHOLDER]
    assert [hit.object.id for hit in hk03] == [HOLDCO]
    assert hk03[0].subject.id == SHAREHOLDER
    assert [hit.object.id for hit in hk04] == [SUBSIDIARY]
    assert hk04[0].subject.id == SHAREHOLDER
    assert PLAIN_CUSTOMER not in {hit.object.id for hit in result.hits}
    assert coverage(result, "HK-01").layers["document"] >= 1


def test_hk_03_associate_never_flags_the_connected_person_itself() -> None:
    """Edge case: 联系人 must exclude the connected person (subject != object)."""
    rule_set = ruleset(HK_14A)
    facts, graph = _hk_world(), _hk_graph()

    result = run(rule_set, facts, graph, ["HK-03"])

    assert result.hits
    assert all(hit.subject.id != hit.object.id for hit in result.hits)


def test_hk_05_reports_only_the_undisclosed_connected_transaction() -> None:
    """AC2: the disclosed counterparties are not reported; the undisclosed one is."""
    rule_set = ruleset(HK_14A)
    facts, graph = _hk_world(), _hk_graph()

    result = run(rule_set, facts, graph, ["HK-01", "HK-02", "HK-03", "HK-04", "HK-05"])
    found = hits(result, "HK-05")

    assert len(found) == 1
    assert found[0].object.id == HOLDCO
    assert found[0].subject.id == SHAREHOLDER
    assert found[0].severity == "high"


def test_hk_05_without_a_connected_transaction_chapter_is_data_insufficient() -> None:
    rule_set = ruleset(HK_14A)
    facts = _hk_world()
    facts._facts = [item for item in facts._facts if item.kind != "connected_transaction"]

    result = run(rule_set, facts, _hk_graph(), ["HK-01", "HK-02", "HK-03", "HK-04", "HK-05"])

    assert hits(result, "HK-05") == []
    assert coverage(result, "HK-05").data_insufficient > 0


# --------------------------------------------------------------------------- AC3: PV-01～05


def _bank_world() -> tuple[FakeFacts, FakeGraph]:
    def txn(
        entity_id: UUID | None,
        name: str,
        amount: str,
        direction: str,
        day: tuple[int, int],
        *,
        account_type: str = "corporate",
        paired: UUID | None = None,
    ) -> BankTxnView:
        return BankTxnView(
            id=uuid4(),
            txn_at=datetime(2025, day[0], day[1], 10, 0, tzinfo=UTC),
            amount=amount,
            direction=direction,
            counterparty_name=name,
            counterparty_entity_id=entity_id,
            account_type=account_type,
            paired_txn_id=paired,
        )

    internal_pair_ids = (uuid4(), uuid4())
    bank = [
        # PV-01: same counterparty pays in and receives out within 2 working days
        txn(SUPPLIER_A, "供应商A", "500000.00", "out", (5, 12)),
        txn(SUPPLIER_A, "供应商A", "505000.00", "in", (5, 14)),
        # PV-02: a disclosed related party moves money
        txn(RELATED, "已披露关联方", "800000.00", "out", (6, 10)),
        # PV-03: one large transfer to an unknown counterparty
        txn(UNKNOWN, "未知对手方", "1500000.00", "out", (5, 20)),
        # PV-04: a personal account pays a top-5 customer
        txn(PERSONAL_CUSTOMER, "个人客户", "60000.00", "out", (7, 15), account_type="personal"),
        # PV-05: one large low-frequency transfer right before the period end
        txn(PERIOD_END_CUSTOMER, "期末客户", "1200000.00", "in", (12, 29)),
        # internal transfer pair: both legs must be ignored
        txn(
            INTERNAL_COUNTERPARTY,
            "内部账户",
            "2000000.00",
            "out",
            (8, 1),
            paired=internal_pair_ids[1],
        ),
        txn(
            INTERNAL_COUNTERPARTY,
            "内部账户",
            "2000000.00",
            "in",
            (8, 1),
            paired=internal_pair_ids[0],
        ),
    ]
    facts = [
        top_supplier(SUPPLIER_A, "供应商A", year=2025),
        top_customer(PERSONAL_CUSTOMER, "个人客户", year=2025),
        top_customer(PERIOD_END_CUSTOMER, "期末客户", year=2025),
        fact(
            "disclosed_related_party",
            RELATED,
            ISSUER,
            party_name="已披露关联方",
            party_type="company",
            relation_category="shareholder_5pct",
            relation_text="测试",
        ),
    ]
    graph = FakeGraph(
        nodes=[
            node(ISSUER, "发行人甲股份有限公司"),
            node(SUPPLIER_A, "供应商A"),
            node(RELATED, "已披露关联方"),
            node(UNKNOWN, "未知对手方"),
            node(PERSONAL_CUSTOMER, "个人客户"),
            node(PERIOD_END_CUSTOMER, "期末客户"),
        ]
    )
    return FakeFacts(ISSUER, facts, bank=bank), graph


def test_pv_01_to_05_each_hit_once_with_txn_evidence() -> None:
    """AC3: one hit per pattern, evidence carries the bank txn ids."""
    rule_set = ruleset(CN_PRIVATE)
    facts, graph = _bank_world()

    result = run(rule_set, facts, graph, ["PV-01", "PV-02", "PV-03", "PV-04", "PV-05"])

    for rule_id in ("PV-01", "PV-02", "PV-03", "PV-04", "PV-05"):
        found = hits(result, rule_id)
        assert len(found) == 1, (rule_id, found)
        assert found[0].fact_ids

    assert hits(result, "PV-01")[0].object.id == SUPPLIER_A
    assert hits(result, "PV-02")[0].object.id == RELATED
    assert hits(result, "PV-03")[0].object.id == UNKNOWN
    assert hits(result, "PV-04")[0].object.id == PERSONAL_CUSTOMER
    assert hits(result, "PV-05")[0].object.id == PERIOD_END_CUSTOMER

    # the two legs of the internal transfer never show up in any evidence
    evidence = {fact_id for hit in result.hits for fact_id in hit.fact_ids}
    assert internal_ids(_bank_world()[0]) & evidence == set()


def internal_ids(facts: FakeFacts) -> set[UUID]:
    return {txn.id for txn in facts._bank if txn.paired_txn_id is not None}


def test_pv_01_does_not_pair_transactions_outside_the_window() -> None:
    rule_set = ruleset(CN_PRIVATE)
    facts = FakeFacts(
        ISSUER,
        [top_supplier(SUPPLIER_A, "供应商A", year=2025)],
        bank=[
            BankTxnView(
                id=uuid4(),
                txn_at=datetime(2025, 5, 1, tzinfo=UTC),
                amount="500000",
                direction="out",
                counterparty_name="供应商A",
                counterparty_entity_id=SUPPLIER_A,
            ),
            BankTxnView(
                id=uuid4(),
                txn_at=datetime(2025, 6, 20, tzinfo=UTC),
                amount="500000",
                direction="in",
                counterparty_name="供应商A",
                counterparty_entity_id=SUPPLIER_A,
            ),
        ],
    )

    result = run(rule_set, facts, FakeGraph(nodes=[node(SUPPLIER_A, "供应商A")]), ["PV-01"])

    assert hits(result, "PV-01") == []


def test_pv_04_ignores_corporate_accounts() -> None:
    rule_set = ruleset(CN_PRIVATE)
    facts = FakeFacts(
        ISSUER,
        [top_customer(PERSONAL_CUSTOMER, "个人客户", year=2025)],
        bank=[
            BankTxnView(
                id=uuid4(),
                txn_at=datetime(2025, 7, 15, tzinfo=UTC),
                amount="60000",
                direction="out",
                counterparty_name="个人客户",
                counterparty_entity_id=PERSONAL_CUSTOMER,
                account_type="corporate",
            )
        ],
    )

    result = run(rule_set, facts, FakeGraph(nodes=[node(PERSONAL_CUSTOMER, "个人客户")]), ["PV-04"])

    assert hits(result, "PV-04") == []


def test_internal_transfer_legs_can_be_included_explicitly() -> None:
    paired = (uuid4(), uuid4())
    facts = FakeFacts(
        ISSUER,
        [top_supplier(INTERNAL_COUNTERPARTY, "内部账户", year=2025)],
        bank=[
            BankTxnView(
                id=paired[0],
                txn_at=datetime(2025, 8, 1, tzinfo=UTC),
                amount="2000000",
                direction="out",
                counterparty_name="内部账户",
                counterparty_entity_id=INTERNAL_COUNTERPARTY,
                paired_txn_id=paired[1],
            ),
            BankTxnView(
                id=paired[1],
                txn_at=datetime(2025, 8, 1, tzinfo=UTC),
                amount="2000000",
                direction="in",
                counterparty_name="内部账户",
                counterparty_entity_id=INTERNAL_COUNTERPARTY,
                paired_txn_id=paired[0],
            ),
        ],
    )
    rule = custom_rule(
        "PV-01", "bank_pattern", {"pattern": "offsetting_flows", "exclude_paired_transfers": False}
    )

    outcome = execute(rule, context(facts, FakeGraph(nodes=[node(INTERNAL_COUNTERPARTY, "内部账户")])))

    assert len(outcome.hits) == 1


# --------------------------------------------------------------------------- AC6: no bank data


def test_no_bank_data_is_insufficient_not_not_found() -> None:
    """AC6: PV-01～05 are data_insufficient with dedupe_key ``<rule>:-:-``."""
    rule_set = ruleset(CN_PRIVATE)
    facts = FakeFacts(
        ISSUER,
        [
            top_customer(CUSTOMER, "客户丁", year=2025),
            top_supplier(SUPPLIER, "供应商戊", year=2025),
            fact(
                "disclosed_related_party",
                RELATED,
                ISSUER,
                party_name="关联方",
                party_type="company",
                relation_category="other",
                relation_text="测试",
            ),
        ],
    )

    result = run(
        rule_set,
        facts,
        FakeGraph(nodes=[node(CUSTOMER, "客户丁"), node(SUPPLIER, "供应商戊")]),
        ["PV-01", "PV-02", "PV-03", "PV-04", "PV-05"],
    )

    assert result.hits == []
    for rule_id in ("PV-01", "PV-02", "PV-03", "PV-04", "PV-05"):
        flags = insufficient(result, rule_id)
        assert len(flags) == 1, rule_id
        assert flags[0].dedupe_key == f"{rule_id}:-:-"
        assert flags[0].severity == "info"
        assert "bank_transactions" in flags[0].missing_requirements


# --------------------------------------------------------------------------- AC4: PV-06


def contract(
    counterparty: UUID, name: str, price: str, *, subject: str = "钢材", unit: str = "元/吨"
) -> FactView:
    return fact(
        "contract_term",
        ISSUER,
        counterparty,
        counterparty_name=name,
        **{"subject": subject},
        unit_price={"value": price, "currency": "CNY", "unit_text": unit},
        settlement="net_30",
        credit_days=30,
    )


def test_pv_06_flags_only_the_outlier_contract() -> None:
    """AC4: 5 comparable contracts, one 40% above the median."""
    rule_set = ruleset(CN_PRIVATE)
    facts = FakeFacts(
        ISSUER,
        [
            contract(CONTRACT_A, "合同方A", "100"),
            contract(CONTRACT_B, "合同方B", "100"),
            contract(CONTRACT_C, "合同方C", "100"),
            contract(CONTRACT_D, "合同方D", "100"),
            contract(CONTRACT_OUTLIER, "合同方E", "140"),
        ],
    )

    result = run(rule_set, facts, FakeGraph(), ["PV-06"])
    found = hits(result, "PV-06")

    assert len(found) == 1
    assert found[0].object.id == CONTRACT_OUTLIER
    assert "单价" in found[0].detail
    assert "40%" in found[0].detail


def test_pv_06_small_sample_is_data_insufficient() -> None:
    """AC4: fewer than min_samples comparable contracts → data_insufficient."""
    rule_set = ruleset(CN_PRIVATE)
    facts = FakeFacts(
        ISSUER, [contract(CONTRACT_A, "合同方A", "100"), contract(CONTRACT_B, "合同方B", "180")]
    )

    result = run(rule_set, facts, FakeGraph(), ["PV-06"])

    assert hits(result, "PV-06") == []
    assert len(insufficient(result, "PV-06")) == 1
    assert coverage(result, "PV-06").data_insufficient == 2


def test_pv_06_different_units_are_not_compared() -> None:
    """Edge case: 元/件 vs 元/吨 → data_insufficient instead of a false deviation."""
    facts = FakeFacts(
        ISSUER,
        [
            contract(CONTRACT_A, "合同方A", "100", unit="元/件"),
            contract(CONTRACT_B, "合同方B", "100", unit="元/吨"),
            contract(CONTRACT_C, "合同方C", "100", unit="元/吨"),
            contract(CONTRACT_OUTLIER, "合同方E", "140", unit="元/吨"),
        ],
    )
    rule = custom_rule("PV-06", "terms_deviation", {"field": "unit_price", "max_deviation": "0.30"})

    result = execute(rule, context(facts, FakeGraph()))

    assert result.hits == []
    assert result.data_insufficient == 4
    assert result.notes["unit_mismatch"] == ["钢材"]


def test_pv_06_credit_days_uses_the_integer_field() -> None:
    facts = FakeFacts(
        ISSUER,
        [
            fact("contract_term", ISSUER, CONTRACT_A, counterparty_name="A", credit_days=30),
            fact("contract_term", ISSUER, CONTRACT_B, counterparty_name="B", credit_days=30),
            fact("contract_term", ISSUER, CONTRACT_C, counterparty_name="C", credit_days=30),
            fact("contract_term", ISSUER, CONTRACT_OUTLIER, counterparty_name="E", credit_days=90),
        ],
    )
    rule = custom_rule("PV-06", "terms_deviation", {"field": "credit_days", "max_deviation": "0.30"})

    outcome = execute(rule, context(facts, FakeGraph()))

    assert [hit.object.id for hit in outcome.hits] == [CONTRACT_OUTLIER]
    assert "信用期" in outcome.hits[0].detail


# --------------------------------------------------------------------------- AC5 (PV-07)


def visit(address: str, name: str = "张伟", org: str = "受访单位") -> FactView:
    return fact(
        "visit_record",
        VISIT_PARTY,
        None,
        visited_on=TODAY.isoformat(),
        address=address,
        interviewee_name=name,
        org_name=org,
    )


def test_pv_07_address_overlap_normalises_administrative_suffixes() -> None:
    rule_set = ruleset(CN_PRIVATE)
    facts = FakeFacts(
        ISSUER,
        [visit("深圳市南山区科技园路1号")],
        registry=[
            registry(
                "basic",
                ADDRESS_ENTITY,
                name="关联公司",
                status="active",
                registered_address="广东省深圳市南山区科技园路1号",
            )
        ],
    )
    graph = FakeGraph(nodes=[node(ADDRESS_ENTITY, "关联公司"), node(VISIT_PARTY, "受访单位")])

    result = run(rule_set, facts, graph, ["PV-07"])
    found = hits(result, "PV-07")

    assert len(found) == 1
    assert found[0].subject.id == ADDRESS_ENTITY
    assert found[0].object.id == VISIT_PARTY


def test_pv_07_short_names_are_not_matched() -> None:
    """Edge case: names shorter than min_name_length must not match (张伟 式误报)."""
    facts = FakeFacts(
        ISSUER,
        [visit("", name="张伟")],
        registry=[registry("basic", ADDRESS_ENTITY, name="张伟", status="active")],
    )
    graph = FakeGraph(nodes=[node(ADDRESS_ENTITY, "张伟"), node(VISIT_PARTY, "受访单位")])
    rule = custom_rule(
        "PV-07",
        "address_overlap",
        {"visit_field": "interviewee_name", "entity_field": "name", "min_name_length": 3},
    )

    outcome = execute(rule, context(facts, graph))

    assert outcome.hits == []


def test_normalize_address_handles_nfkc_and_whitespace() -> None:
    assert addresses_match(" 广东省 深圳市南山区 科技园路1号 ", "深圳市南山区科技园路1号")
    assert not addresses_match("北京市朝阳区建国路1号", "上海市朝阳区建国路1号")
    assert normalize_address("ＳＺ 科技园") == "SZ科技园"


# --------------------------------------------------------------------------- AC5: KYB-01～03


def _kyb_registry() -> list[RegistryFactView]:
    return [registry("shareholder", ISSUER, holders=[{"holder_name": "甲", "holder_type": "natural_person"}])]


def owner(person: UUID, name: str, ratio: str, *, fact_id: UUID | None = None) -> UboOwner:
    path: list[dict[str, Any]] = [{"edge_key": uuid4().hex * 2, "rel_type": "HOLDS", "ratio": ratio}]
    if fact_id is not None:
        path[0]["fact_ids"] = [str(fact_id)]
    return UboOwner(person_entity_id=person, person_name=name, ratio=ratio, path=path, incomplete=False)


def ubo_result(
    *owners: UboOwner,
    incomplete: bool = False,
    cycles: bool = False,
) -> UboGraphResult:
    return UboGraphResult(
        root_entity_id=ISSUER,
        owners=list(owners),
        incomplete=incomplete,
        cycles_truncated=cycles,
        layers={"akshare": 2},
    )


def _kyb_facts() -> list[FactView]:
    return [
        officer(P_CEO, "行政总裁乙", positions=["ceo"], position_text="行政总裁"),
        officer(P_SECRETARY, "公司秘书丙", positions=["secretary"], position_text="公司秘书"),
    ]


def test_kyb_01_lists_only_natural_persons_at_or_above_25_percent() -> None:
    """AC5: 26% counts, 24% does not, two paths of one person sum to 30% in one row."""
    rule_set = ruleset(KYB_UBO)
    facts = FakeFacts(
        ISSUER,
        [*_kyb_facts(), shareholder(P_MAJOR, "0.26", name="甲")],
        registry=_kyb_registry(),
    )
    graph = FakeGraph(
        ubo=ubo_result(
            owner(P_MAJOR, "甲", "0.26"),
            owner(P_MINOR, "乙", "0.24"),
            owner(P_TWO_PATHS, "丙", "0.10"),
            owner(P_TWO_PATHS, "丙", "0.20"),
        )
    )

    result = run(rule_set, facts, graph, ["KYB-01"])
    found = hits(result, "KYB-01")

    assert {hit.object.id for hit in found} == {P_MAJOR, P_TWO_PATHS}
    assert all(hit.rule_id == "KYB-01" for hit in found)
    assert len([hit for hit in found if hit.object.id == P_TWO_PATHS]) == 1
    two_paths = next(hit for hit in found if hit.object.id == P_TWO_PATHS)
    assert "30%" in two_paths.detail
    assert graph.ubo_calls
    assert graph.ubo_calls[0].max_hops == 10
    assert coverage(result, "KYB-01").layers["akshare"] == 2


def test_kyb_01_threshold_is_inclusive() -> None:
    rule_set = ruleset(KYB_UBO)
    facts = FakeFacts(ISSUER, [shareholder(P_MAJOR, "0.25", name="甲")], registry=_kyb_registry())
    graph = FakeGraph(ubo=ubo_result(owner(P_MAJOR, "甲", "0.25")))

    result = run(rule_set, facts, graph, ["KYB-01"])

    assert [hit.object.id for hit in hits(result, "KYB-01")] == [P_MAJOR]


def test_kyb_02_lists_controllers_without_25_percent() -> None:
    """AC5: control arrangements / voting proxies / concert parties are actual controllers."""
    rule_set = ruleset(KYB_UBO)
    facts = FakeFacts(
        ISSUER,
        [
            fact(
                "control_arrangement",
                P_CONTROL,
                ISSUER,
                controller_name="实际控制人",
                company_name="发行人甲股份有限公司",
                control_type="agreement_control",
                ratio={"value": "0.10"},
                basis_text="协议控制",
            ),
            fact(
                "voting_proxy",
                ISSUER,
                P_PROXY,
                principal_name="发行人甲股份有限公司",
                proxy_name="受托人",
                basis_text="表决权委托",
            ),
            fact(
                "concert_party",
                P_CONCERT,
                SHAREHOLDER,
                parties=["一致行动甲", "一致行动乙"],
                basis_text="一致行动协议",
            ),
        ],
        registry=_kyb_registry(),
    )
    graph = FakeGraph(
        ubo=ubo_result(), nodes=[node(P_CONCERT, "一致行动甲", "person"), node(SHAREHOLDER, "股东")]
    )

    result = run(rule_set, facts, graph, ["KYB-02"])
    found = hits(result, "KYB-02")

    ids = {hit.object.id for hit in found}
    assert {P_CONTROL, P_PROXY, P_CONCERT} <= ids
    assert all(hit.rule_id == "KYB-02" for hit in found)


def test_kyb_03_falls_back_to_senior_management_only_without_owners() -> None:
    """AC5: KYB-03 lists executives (chairman/ceo/cfo/director) only when nothing was found."""
    rule_set = ruleset(KYB_UBO)
    facts = FakeFacts(ISSUER, _kyb_facts(), registry=_kyb_registry())
    graph = FakeGraph(ubo=ubo_result())

    result = run(rule_set, facts, graph, ["KYB-03"])
    found = hits(result, "KYB-03")

    assert [hit.object.id for hit in found] == [P_CEO]
    assert "待客户提供" in found[0].detail


def test_kyb_03_does_not_run_when_owners_exist() -> None:
    rule_set = ruleset(KYB_UBO)
    facts = FakeFacts(
        ISSUER,
        [*_kyb_facts(), shareholder(P_MAJOR, "0.30", name="甲")],
        registry=_kyb_registry(),
    )
    graph = FakeGraph(ubo=ubo_result(owner(P_MAJOR, "甲", "0.30")))

    result = run(rule_set, facts, graph, ["KYB-03"])

    assert hits(result, "KYB-03") == []


def test_ubo_cycle_is_truncated_and_marked_approximate() -> None:
    """Edge case: A↔B circular holding terminates, is truncated and marked approximate."""
    facts = FakeFacts(ISSUER, [shareholder(P_MAJOR, "0.30", name="甲")], registry=_kyb_registry())
    graph = FakeGraph(ubo=ubo_result(owner(P_MAJOR, "甲", "0.30"), cycles=True))
    rule = custom_rule("KYB-01", "ubo", {"root_sets": ["issuer"], "threshold": "0.25", "max_hops": 10})

    outcome = execute(rule, context(facts, graph))

    assert len(outcome.hits) == 1
    assert outcome.notes["cycles_truncated"] is True
    assert "环形持股" in outcome.hits[0].detail
    assert len(graph.ubo_calls) == 1  # no recursion, one graph call


def test_ubo_missing_layer_keeps_the_partial_result() -> None:
    """AC5: incomplete=true still returns the owners already computed."""
    facts = FakeFacts(ISSUER, [shareholder(P_MAJOR, "0.30", name="甲")], registry=_kyb_registry())
    graph = FakeGraph(ubo=ubo_result(owner(P_MAJOR, "甲", "0.30"), incomplete=True))
    rule = custom_rule("KYB-01", "ubo", {"root_sets": ["issuer"], "threshold": "0.25"})

    outcome = execute(rule, context(facts, graph))

    assert outcome.notes["incomplete"] is True
    assert [hit.object.id for hit in outcome.hits] == [P_MAJOR]
    assert "不完整" in outcome.hits[0].detail


def test_ubo_uses_person_entity_id_not_the_name() -> None:
    """Edge case: two paths of the same person sum; a same-named different person does not."""
    same_name = UUID(int=99)
    facts = FakeFacts(ISSUER, [shareholder(P_MAJOR, "0.26", name="甲")], registry=_kyb_registry())
    graph = FakeGraph(
        ubo=ubo_result(
            owner(P_MAJOR, "甲", "0.20"),
            owner(P_MAJOR, "同名甲", "0.10"),
            owner(same_name, "甲", "0.31"),
        )
    )
    rule = custom_rule("KYB-01", "ubo", {"root_sets": ["issuer"], "threshold": "0.25"})

    outcome = execute(rule, context(facts, graph))

    assert len(outcome.hits) == 2
    assert {hit.object.id for hit in outcome.hits} == {P_MAJOR, same_name}
    by_person = {hit.object.id: hit for hit in outcome.hits}
    assert "30%" in by_person[P_MAJOR].detail


# --------------------------------------------------------------------------- AC8: cn_ipo 1.1.0 end-to-end


def test_cn_ipo_1_1_0_runs_every_rule_on_the_m1_graph() -> None:
    """AC8: no unknown executor; CN-05～07 are data_insufficient; all 11 coverage rows exist."""
    rule_set = ruleset(CN_IPO)
    assert rule_set.version == "1.1.0"

    customer = UUID(int=80)
    path_dir = UUID(int=81)
    facts = FakeFacts(
        ISSUER,
        [
            shareholder(SHAREHOLDER, "0.30", name="股东乙有限公司"),
            officer(DIRECTOR, "董事丙"),
            top_customer(customer, "客户丁有限公司", year=2024, share="0.20"),
            top_supplier(customer, "客户丁有限公司", year=2023),
            fact(
                "trust_or_platform",
                ISSUER,
                UUID(int=82),
                vehicle_name="员工持股平台一号",
                vehicle_type="employee_platform",
                holding_company_name="发行人甲股份有限公司",
            ),
        ],
    )
    graph = FakeGraph(
        nodes=[
            node(ISSUER, "发行人甲股份有限公司"),
            node(SHAREHOLDER, "股东乙有限公司"),
            node(DIRECTOR, "董事丙", "person"),
            node(customer, "客户丁有限公司"),
        ],
        edges=[edge(path_dir, SHAREHOLDER, "DIRECTOR_OF"), edge(path_dir, customer, "DIRECTOR_OF")],
    )

    result = run(rule_set, facts, graph)

    covered = {item.rule_id for item in result.coverage}
    assert covered == {f"CN-{index:02d}" for index in range(1, 12)}
    assert len(result.coverage) == 11
    # CN-05/CN-06 need the registry layer, which the M1 graph does not have.
    for rule_id in ("CN-05", "CN-06"):
        assert hits(result, rule_id) == []
        assert len(insufficient(result, rule_id)) == 1
    # CN-07 only needs officer + counterparty facts: it runs (no unknown executor), finds no
    # former-employee link on the M1 graph and still reports a coverage row.
    assert hits(result, "CN-07") == []
    assert coverage(result, "CN-07").hits == 0
    # the M1 rules still behave (e2e asserts CN-01/CN-04/CN-09 hits)
    assert hits(result, "CN-04")
    assert hits(result, "CN-01")
