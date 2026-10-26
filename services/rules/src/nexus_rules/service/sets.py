"""Entity sets and read ports for the rule engine (plan.md T12, services/rules/README.md).

Everything in this module is pure: facts and graph edges are supplied through the
``FactsPort`` / ``GraphPort`` protocols. The concrete adapters (Postgres, graph HTTP) live in
T19; the unit tests use in-memory fakes.
"""

from __future__ import annotations

import calendar
from collections import deque
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol
from uuid import UUID, uuid4

from nexus_contracts.generated.internal import (
    GraphNode,
    NeighborQuery,
    NeighborResult,
    PathQuery,
    PathQueryResult,
    RelType,
    UboGraphResult,
    UboQuery,
)

#: The engine is project-scoped by its caller, not by ``run_ruleset``; graph adapters bind the
#: real project and replace this placeholder before calling the graph service.
NO_PROJECT_ID = UUID(int=0)

VERIFIED_STATUSES = frozenset({"verified", "verified_fuzzy"})

#: README "实体集合": relations that count as equities or offices for the counterparty-side
#: data check (``per_target_data_check``).
DATA_REL_TYPES = frozenset({"HOLDS", "DIRECTOR_OF", "EXECUTIVE_OF", "LEGAL_REP_OF", "SUPERVISOR_OF"})

#: spec 13 关系强弱: everything else (including SAME_PERSON / SAME_COMPANY) is strong.
WEAK_REL_TYPES = frozenset({"SAME_ADDRESS", "SAME_CONTACT", "POSSIBLY_SAME_PERSON", "POSSIBLY_SAME_COMPANY"})

#: ``requires_all`` / ``allow_empty`` prefixes for M2–M4 data layers. Registry facts live in
#: ``registry_facts`` (``registry:basic``, ``registry:change_record``…); bank transactions are rows,
#: not facts, but the engine only asks ``has_verified(kind)`` about them.
REGISTRY_PREFIX = "registry:"
BANK_TRANSACTIONS = "bank_transactions"

#: Offices that make someone a 14A "director or chief executive" / a CN-07 former employee.
MANAGEMENT_POSITIONS = frozenset({"chairman", "director", "independent_director", "supervisor", "ceo"})

ENTITY_SET_NAMES = frozenset(
    {
        "issuer",
        "issuer_side",
        "counterparties",
        "customers",
        "suppliers",
        "shareholders",
        "officers",
        "disclosed_related_parties",
        "controlled_by_controller",
        # M2–M4 (planning/plan-m2m4.md#3 实体集合)
        "substantial_shareholders",
        "connected_persons",
        "controlled_companies",
        "former_officers",
        "cornerstone_investors",
        "cornerstone_counterparties",
        "underwriters",
        "contract_counterparties",
        "visit_subjects",
        "ubo_targets",
    }
)


@dataclass(frozen=True)
class FactView:
    """One extracted fact, as consumed by the rule engine.

    ``subject_id`` is the actor (holder / person / parent company / issuer for a customer row)
    and ``object_id`` the object (held company / employer / subsidiary / counterparty). The
    helpers below also tolerate the reverse orientation when one side is the issuer group.
    Only ``verified`` and ``verified_fuzzy`` facts participate in rules.
    """

    kind: str
    payload: Mapping[str, Any]
    subject_id: UUID | None = None
    object_id: UUID | None = None
    verify_status: str = "verified"
    id: UUID = field(default_factory=uuid4)

    @property
    def verified(self) -> bool:
        return self.verify_status in VERIFIED_STATUSES


class FactsPort(Protocol):
    def facts(self, kind: str) -> list[FactView]: ...

    def issuer_entity_id(self) -> UUID: ...

    def registry_facts(self, fact_kind: str) -> list[RegistryFactView]: ...

    def bank_transactions(self) -> list[BankTxnView]: ...


class GraphPort(Protocol):
    def find_paths(self, query: PathQuery) -> PathQueryResult: ...

    def neighbors(self, query: NeighborQuery) -> NeighborResult: ...

    def compute_ubo(self, query: UboQuery) -> UboGraphResult: ...


@dataclass(frozen=True)
class RegistryFactView:
    """One row of ``registry_facts`` (M2 工商数据层).

    Registry facts are cached provider data, not extracted document facts, so they have no
    ``verify_status``: a row that exists is usable. ``provider`` feeds ``coverage.layers``.
    """

    fact_kind: str
    payload: Mapping[str, Any]
    entity_id: UUID | None = None
    provider: str = "document"
    id: UUID = field(default_factory=uuid4)

    @property
    def kind(self) -> str:
        return f"{REGISTRY_PREFIX}{self.fact_kind}"

    @property
    def verified(self) -> bool:
        return True

    @property
    def is_deleted(self) -> bool:
        return False

    @property
    def subject_id(self) -> UUID | None:
        return self.entity_id

    @property
    def object_id(self) -> UUID | None:
        return self.entity_id


@dataclass(frozen=True)
class BankTxnView:
    """One ``bank_transactions`` row joined with its account, for ``bank_pattern`` (cn_private).

    ``account_type`` comes from ``bank_accounts`` (``corporate`` / ``personal``); ``paired_txn_id``
    marks the two legs of an internal transfer, which PV-01–05 must not count twice.
    """

    id: UUID
    txn_at: datetime
    amount: Decimal | str | int
    direction: str
    counterparty_name: str | None = None
    counterparty_entity_id: UUID | None = None
    counterparty_acct_hash: str | None = None
    account_type: str = "corporate"
    paired_txn_id: UUID | None = None
    currency: str = "CNY"
    summary: str | None = None
    is_deleted: bool = False

    @property
    def kind(self) -> str:
        return BANK_TRANSACTIONS

    @property
    def verified(self) -> bool:
        return not self.is_deleted

    @property
    def amount_value(self) -> Decimal:
        value = as_decimal(self.amount)
        return value if value is not None else Decimal(0)

    @property
    def counterparty_key(self) -> str:
        """Stable grouping key: resolved entity, else account hash, else normalised name."""
        if self.counterparty_entity_id is not None:
            return f"entity:{self.counterparty_entity_id}"
        if self.counterparty_acct_hash:
            return f"acct:{self.counterparty_acct_hash}"
        return f"name:{(self.counterparty_name or '').strip()}"

    @property
    def is_paired(self) -> bool:
        return self.paired_txn_id is not None


class FactIndex:
    """Verified facts grouped by kind, fetched lazily and cached for one engine run.

    ``registry:<fact_kind>`` and ``bank_transactions`` are served by the optional
    ``registry_facts`` / ``bank_transactions`` port methods; ports that only implement ``facts``
    (M1) fall back to empty registry/bank views, so ``requires_all`` reports data_insufficient.
    """

    def __init__(self, port: FactsPort) -> None:
        self._port = port
        self._cache: dict[str, tuple[Any, ...]] = {}

    def all(self, kind: str) -> tuple[Any, ...]:
        if kind not in self._cache:
            self._cache[kind] = tuple(self._load(kind))
        return self._cache[kind]

    def _load(self, kind: str) -> Iterable[Any]:
        if kind == BANK_TRANSACTIONS:
            loader = getattr(self._port, "bank_transactions", None)
            return loader() if loader is not None else []
        if kind.startswith(REGISTRY_PREFIX):
            fact_kind = kind[len(REGISTRY_PREFIX) :]
            loader = getattr(self._port, "registry_facts", None)
            if loader is not None:
                return loader(fact_kind)
            # A port that only knows ``facts`` may still surface registry rows under the
            # ``registry:<kind>`` fact kind (used by simple fakes).
            return [
                RegistryFactView(
                    fact_kind=fact_kind,
                    payload=fact.payload,
                    entity_id=fact.object_id or fact.subject_id,
                    id=fact.id,
                )
                for fact in self._port.facts(kind)
            ]
        return self._port.facts(kind)

    def verified(self, kind: str) -> tuple[Any, ...]:
        return tuple(
            item
            for item in self.all(kind)
            if getattr(item, "verified", True) and not getattr(item, "is_deleted", False)
        )

    def has_verified(self, kind: str) -> bool:
        return bool(self.verified(kind))

    def verified_many(self, kinds: Iterable[str]) -> list[FactView]:
        out: list[FactView] = []
        for kind in kinds:
            out.extend(self.verified(kind))
        return out

    def registry(self, fact_kind: str) -> tuple[RegistryFactView, ...]:
        """Registry rows of one fact kind (``basic``, ``change_record``…)."""
        return tuple(
            item
            for item in self.verified(f"{REGISTRY_PREFIX}{fact_kind}")
            if isinstance(item, RegistryFactView)
        )

    def registry_for(self, fact_kind: str, entity_id: UUID) -> tuple[RegistryFactView, ...]:
        return tuple(row for row in self.registry(fact_kind) if row.entity_id == entity_id)

    def transactions(self) -> tuple[BankTxnView, ...]:
        """Live bank transactions (soft-deleted rows never take part in rules)."""
        return tuple(item for item in self.verified(BANK_TRANSACTIONS) if isinstance(item, BankTxnView))


@dataclass(frozen=True)
class EntitySets:
    issuer: frozenset[UUID]
    shareholders: frozenset[UUID]
    officers: frozenset[UUID]
    disclosed_related_parties: frozenset[UUID]
    controlled_by_controller: frozenset[UUID]
    issuer_side: frozenset[UUID]
    customers: frozenset[UUID]
    suppliers: frozenset[UUID]
    counterparties: frozenset[UUID]
    subsidiaries: frozenset[UUID]
    # M2–M4
    substantial_shareholders: frozenset[UUID] = frozenset()
    connected_persons: frozenset[UUID] = frozenset()
    controlled_companies: frozenset[UUID] = frozenset()
    former_officers: frozenset[UUID] = frozenset()
    cornerstone_investors: frozenset[UUID] = frozenset()
    cornerstone_counterparties: frozenset[UUID] = frozenset()
    underwriters: frozenset[UUID] = frozenset()
    contract_counterparties: frozenset[UUID] = frozenset()
    visit_subjects: frozenset[UUID] = frozenset()
    ubo_targets: frozenset[UUID] = frozenset()

    def get(self, name: str) -> frozenset[UUID]:
        if name not in ENTITY_SET_NAMES:
            raise KeyError(f"unknown entity set: {name}")
        value: frozenset[UUID] = getattr(self, name)
        return value


# --------------------------------------------------------------------------- value helpers


def as_decimal(value: Any) -> Decimal | None:
    """Parse a contract decimal (string or already-Decimal), returning ``None`` if absent."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def ratio_of(value: Any) -> Decimal | None:
    """Extract a ratio from ``{"value": "0.12"}`` or a bare decimal."""
    if isinstance(value, Mapping):
        return as_decimal(value.get("value"))
    return as_decimal(value)


def rel_type_of(value: Any) -> str:
    root = getattr(value, "root", value)
    return str(root)


def provider_of(value: Any) -> str:
    root = getattr(value, "root", value)
    return str(root)


def threshold_decimal(thresholds: Mapping[str, Any], key: str, default: str = "0") -> Decimal:
    value = as_decimal(thresholds.get(key))
    return value if value is not None else Decimal(default)


def as_date(value: Any) -> date | None:
    """Parse a contract date (``YYYY-MM-DD``) / ``date`` / ``datetime``; ``None`` if unusable."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        return None


def months_before(day: date, months: int) -> date:
    """``day`` shifted back by exactly ``months`` calendar months (clamped to month end)."""
    total = day.year * 12 + (day.month - 1) - months
    year, month_index = divmod(total, 12)
    month = month_index + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def working_days_between(left: date, right: date) -> int:
    """Number of Mon–Fri days between two dates (inclusive of neither endpoint)."""
    if right < left:
        left, right = right, left
    days = 0
    cursor = left + timedelta(days=1)
    while cursor < right:
        if cursor.weekday() < 5:
            days += 1
        cursor += timedelta(days=1)
    return days


def fact_entities(index: FactIndex, kind: str, group: frozenset[UUID]) -> frozenset[UUID]:
    """Entities of one fact kind, taking the side that is not the issuer group."""
    entities: set[UUID] = set()
    for fact in index.verified(kind):
        other, _ = _other_side(fact, group)
        if other is not None:
            entities.add(other)
    return frozenset(entities)


def officer_entries(index: FactIndex, group: frozenset[UUID]) -> Iterator[tuple[FactView, UUID]]:
    """Yield ``(officer fact, person entity)`` for facts whose employer is in the issuer group."""
    for fact in index.verified("officer"):
        other, issuer_side = _other_side(fact, group)
        if other is None or issuer_side is None or issuer_side not in group:
            continue
        yield fact, other


def positions_of(fact: FactView) -> frozenset[str]:
    raw = fact.payload.get("positions")
    if isinstance(raw, list):
        return frozenset(str(item) for item in raw)
    text = str(fact.payload.get("position_text") or "")
    out: set[str] = set()
    if "董事" in text:
        out.add("director")
    if "监事" in text:
        out.add("supervisor")
    if "总经理" in text or "行政总裁" in text or "首席执行官" in text:
        out.add("ceo")
    if "董事长" in text:
        out.add("chairman")
    return frozenset(out)


def tenure_overlaps(fact: FactView, today: date, lookback_months: int) -> bool:
    """Whether an office held per ``fact`` overlaps the last ``lookback_months`` months."""
    start = as_date(fact.payload.get("term_start"))
    end = as_date(fact.payload.get("term_end"))
    window_start = months_before(today, lookback_months)
    if end is not None and end < window_start:
        return False
    if start is not None and start > today:
        return False
    return True


def _other_side(fact: FactView, group: frozenset[UUID]) -> tuple[UUID | None, UUID | None]:
    """Return ``(other, issuer_side)`` for a fact that connects to the issuer group."""
    subject, obj = fact.subject_id, fact.object_id
    if subject in group:
        return obj, subject
    if obj in group:
        return subject, obj
    return subject, obj


def counterparty_id(fact: FactView, group: frozenset[UUID]) -> UUID | None:
    """Counterparty entity of a ``top_customer`` / ``top_supplier`` fact."""
    other, _ = _other_side(fact, group)
    return other


def party_id(fact: FactView, group: frozenset[UUID]) -> UUID | None:
    """Related-party entity of a ``disclosed_related_party`` fact."""
    other, _ = _other_side(fact, group)
    return other


# --------------------------------------------------------------------------- graph helpers


def _chunks(items: list[UUID], size: int) -> Iterable[list[UUID]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def neighbor_result(
    graph: GraphPort,
    entity_ids: Iterable[UUID],
    *,
    rel_types: Iterable[str] | None = None,
    include_weak: bool = True,
) -> NeighborResult:
    """Fetch one-hop neighbours in graph-contract sized chunks (max 500 ids)."""
    from nexus_contracts.generated.internal import GraphBackend

    ids = sorted(set(entity_ids), key=str)
    edges = []
    nodes: dict[UUID, GraphNode] = {}
    for chunk in _chunks(ids, 500):
        query = NeighborQuery(
            project_id=NO_PROJECT_ID,
            entity_ids=chunk,
            rel_types=[RelType.model_validate(t) for t in rel_types] if rel_types else None,
            include_weak=include_weak,
        )
        result = graph.neighbors(query)
        edges.extend(result.edges)
        for node in result.nodes:
            nodes.setdefault(node.id, node)
    return NeighborResult(
        edges=edges,
        nodes=list(nodes.values()),
        backend=GraphBackend.model_validate("pg_snapshot"),
    )


def find_paths(
    graph: GraphPort,
    sources: Iterable[UUID],
    target: UUID,
    *,
    max_hops: int,
    rel_types: Iterable[str] | None = None,
    include_weak: bool = False,
    exclude_entities: Iterable[UUID] = (),
) -> PathQueryResult:
    """Run one graph path query, splitting sources into contract-sized chunks (max 200)."""
    from nexus_contracts.generated.internal import GraphBackend

    source_ids = sorted(set(sources), key=str)
    excluded = sorted(set(exclude_entities), key=str)
    paths = []
    truncated = False
    for chunk in _chunks(source_ids, 200):
        query = PathQuery(
            project_id=NO_PROJECT_ID,
            sources=chunk,
            targets=[target],
            max_hops=max_hops,
            rel_types=[RelType.model_validate(t) for t in rel_types] if rel_types else None,
            include_weak=include_weak,
            exclude_entities=excluded,
            limit=50,
        )
        result = graph.find_paths(query)
        paths.extend(result.paths)
        truncated = truncated or result.truncated
    return PathQueryResult(
        paths=paths,
        backend=GraphBackend.model_validate("pg_snapshot"),
        truncated=truncated,
    )


# --------------------------------------------------------------------------- set computation


def _issuer_group(index: FactIndex, issuer: UUID) -> frozenset[UUID]:
    group: set[UUID] = {issuer}
    facts = index.verified("subsidiary")
    changed = len(facts) > 0
    rounds = 0
    while changed and rounds <= len(facts):
        changed = False
        rounds += 1
        for fact in facts:
            subject, obj = fact.subject_id, fact.object_id
            if subject is None or obj is None:
                continue
            if subject in group and obj not in group:
                group.add(obj)
                changed = True
            elif obj in group and subject not in group:
                group.add(subject)
                changed = True
    return frozenset(group)


def _shareholder_ratios(index: FactIndex, issuer: UUID) -> dict[UUID, Decimal | None]:
    """Effective (multiplied) share of every direct/indirect holder of the issuer.

    ``None`` means the chain has a missing ratio somewhere. Companies already expanded are not
    expanded again, so circular holdings terminate; when the same holder is reached twice the
    larger known ratio wins.
    """
    edges: list[tuple[UUID, UUID, Decimal | None]] = []
    for fact in index.verified("shareholder"):
        subject, obj = fact.subject_id, fact.object_id
        if subject is None or obj is None:
            continue
        holder, held = subject, obj
        if subject == issuer and obj != issuer:
            # tolerate facts resolved in the opposite orientation
            holder, held = obj, subject
        edges.append((held, holder, ratio_of(fact.payload.get("ratio"))))

    ratios: dict[UUID, Decimal | None] = {}
    expanded: set[UUID] = {issuer}
    queue: deque[tuple[UUID, Decimal | None]] = deque([(issuer, Decimal(1))])
    while queue:
        held, parent_ratio = queue.popleft()
        for edge_held, holder, ratio in edges:
            if edge_held != held:
                continue
            effective: Decimal | None = None
            if parent_ratio is not None and ratio is not None:
                effective = parent_ratio * ratio
            known = ratios.get(holder)
            if holder not in ratios or (effective is not None and (known is None or effective > known)):
                ratios[holder] = effective
            if holder not in expanded:
                expanded.add(holder)
                queue.append((holder, effective))
    return ratios


def _shareholders(index: FactIndex, issuer: UUID, minimum: Decimal) -> frozenset[UUID]:
    """Direct and indirect holders of the issuer at or above ``shareholder_min_ratio``.

    A missing ratio is kept (the prospectus did not state it, which is not evidence of being
    below the threshold).
    """
    return frozenset(
        holder
        for holder, ratio in _shareholder_ratios(index, issuer).items()
        if ratio is None or ratio >= minimum
    )


def _holders_above(index: FactIndex, issuer: UUID, minimum: Decimal) -> frozenset[UUID]:
    """Holders whose *known* effective ratio reaches ``minimum`` (``substantial_shareholders``)."""
    return frozenset(
        holder
        for holder, ratio in _shareholder_ratios(index, issuer).items()
        if ratio is not None and ratio >= minimum
    )


def effective_shares(index: FactIndex, issuer: UUID) -> dict[UUID, Decimal | None]:
    """Public view of the multiplied share of every holder (used by ``connected_party``)."""
    return _shareholder_ratios(index, issuer)


def _officers(index: FactIndex, group: frozenset[UUID]) -> frozenset[UUID]:
    officers: set[UUID] = set()
    for fact in index.verified("officer"):
        other, issuer_side = _other_side(fact, group)
        if other is not None and issuer_side is not None and issuer_side in group:
            officers.add(other)
    return frozenset(officers)


def _disclosed(index: FactIndex, group: frozenset[UUID]) -> frozenset[UUID]:
    parties: set[UUID] = set()
    for fact in index.verified("disclosed_related_party"):
        entity = party_id(fact, group)
        if entity is not None:
            parties.add(entity)
    return frozenset(parties)


def _controlled_by_controller(index: FactIndex, graph: GraphPort, group: frozenset[UUID]) -> frozenset[UUID]:
    controllers = {
        entity
        for fact in index.verified("disclosed_related_party")
        if str(fact.payload.get("relation_category")) == "actual_controller"
        for entity in [party_id(fact, group)]
        if entity is not None
    }
    if not controllers:
        return frozenset()

    reached: set[UUID] = set()
    for controller in controllers:
        visited = {controller}
        frontier = {controller}
        for _ in range(3):
            if not frontier:
                break
            result = neighbor_result(graph, frontier, rel_types=["HOLDS", "CONTROLS"], include_weak=False)
            node_kind = {node.id: str(node.kind.root) for node in result.nodes}
            next_frontier: set[UUID] = set()
            for edge in result.edges:
                if edge.src not in frontier:
                    continue
                rel = rel_type_of(edge.rel_type)
                if rel == "CONTROLS":
                    next_frontier.add(edge.dst)
                elif rel == "HOLDS":
                    ratio = ratio_of(edge.props.get("ratio"))
                    if ratio is not None and ratio > Decimal("0.5"):
                        next_frontier.add(edge.dst)
            next_frontier -= visited
            next_frontier -= group
            companies = {node for node in next_frontier if node_kind.get(node, "company") == "company"}
            reached |= companies
            visited |= next_frontier
            frontier = companies
    return frozenset(reached)


def _connected_persons(
    index: FactIndex,
    group: frozenset[UUID],
    substantial: frozenset[UUID],
    today: date,
    lookback_months: int,
) -> frozenset[UUID]:
    """HK-01/HK-02/HK-03 关连人士: 在任董监高 ∪ 12 个月内离任的董监高 ∪ 主要股东."""
    cutoff = months_before(today, lookback_months)
    people: set[UUID] = set(substantial)
    for fact, person in officer_entries(index, group):
        end = as_date(fact.payload.get("term_end"))
        start = as_date(fact.payload.get("term_start"))
        if start is not None and start > today:
            continue  # appointed in the future: not a connected person yet
        if end is None or end >= cutoff:
            people.add(person)
    return frozenset(people)


def _former_officers(
    index: FactIndex, group: frozenset[UUID], today: date, lookback_years: int
) -> frozenset[UUID]:
    """Officers whose term ended within ``lookback_years`` (or whose resume says 曾任/离任)."""
    cutoff = months_before(today, lookback_years * 12)
    people: set[UUID] = set()
    for fact, person in officer_entries(index, group):
        end = as_date(fact.payload.get("term_end"))
        if end is not None:
            if cutoff <= end < today:
                people.add(person)
            continue
        resume = str(fact.payload.get("resume_snippet") or "")
        if "曾任" in resume or "离任" in resume:
            people.add(person)
    return frozenset(people)


def _controlled_companies(
    graph: GraphPort,
    connected: frozenset[UUID],
    group: frozenset[UUID],
    control_ratio: Decimal,
) -> frozenset[UUID]:
    """Companies a connected person controls via HOLDS ≥ ``control_ratio`` or CONTROLS (≤ 2 hops)."""
    if not connected:
        return frozenset()
    reached: set[UUID] = set()
    visited: set[UUID] = set(connected)
    frontier: set[UUID] = set(connected)
    for _ in range(2):
        if not frontier:
            break
        result = neighbor_result(graph, frontier, rel_types=["HOLDS", "CONTROLS"], include_weak=False)
        next_frontier: set[UUID] = set()
        for edge in result.edges:
            if edge.src not in frontier:
                continue
            rel = rel_type_of(edge.rel_type)
            if rel == "CONTROLS":
                next_frontier.add(edge.dst)
            elif rel == "HOLDS":
                ratio = ratio_of(edge.props.get("ratio"))
                if ratio is not None and ratio >= control_ratio:
                    next_frontier.add(edge.dst)
        next_frontier -= visited
        next_frontier -= group
        reached |= next_frontier
        visited |= next_frontier
        frontier = next_frontier
    return frozenset(reached)


def compute_entity_sets(
    index: FactIndex,
    graph: GraphPort,
    issuer: UUID,
    thresholds: Mapping[str, Any] | None = None,
    *,
    today: date | None = None,
) -> EntitySets:
    """Compute README#实体集合 for one project."""
    thresholds = thresholds or {}
    day = today or date.today()
    minimum = threshold_decimal(thresholds, "shareholder_min_ratio")
    group = _issuer_group(index, issuer)
    shareholders = _shareholders(index, issuer, minimum)
    officers = _officers(index, group)
    disclosed = _disclosed(index, group)
    controlled = _controlled_by_controller(index, graph, group)

    substantial = _holders_above(
        index, issuer, threshold_decimal(thresholds, "substantial_shareholder_ratio", "0.10")
    )
    connected = _connected_persons(
        index,
        group,
        substantial,
        day,
        int(threshold_decimal(thresholds, "lookback_months", "12")),
    )
    connected_companies = _controlled_companies(
        graph, connected, group, threshold_decimal(thresholds, "control_ratio", "0.30")
    )
    former = _former_officers(
        index, group, day, int(threshold_decimal(thresholds, "former_employee_lookback_years", "5"))
    )
    underwriters = fact_entities(index, "underwriter", group)

    customers = fact_entities(index, "top_customer", group)
    suppliers = fact_entities(index, "top_supplier", group)

    issuer_side = {issuer} | set(shareholders) | set(officers) | set(controlled)
    cornerstone = fact_entities(index, "cornerstone_investor", group)
    return EntitySets(
        issuer=frozenset({issuer}),
        shareholders=shareholders,
        officers=officers,
        disclosed_related_parties=disclosed,
        controlled_by_controller=controlled,
        issuer_side=frozenset(issuer_side),
        customers=customers,
        suppliers=suppliers,
        counterparties=frozenset(customers | suppliers),
        subsidiaries=frozenset(group - {issuer}),
        substantial_shareholders=substantial,
        connected_persons=connected,
        controlled_companies=connected_companies,
        former_officers=former,
        cornerstone_investors=cornerstone,
        cornerstone_counterparties=frozenset(issuer_side | set(underwriters)),
        underwriters=underwriters,
        contract_counterparties=fact_entities(index, "contract_term", group),
        visit_subjects=fact_entities(index, "visit_record", group),
        ubo_targets=frozenset({issuer}),
    )


def build_entity_sets(
    facts: FactsPort,
    graph: GraphPort,
    thresholds: Mapping[str, Any] | None = None,
    *,
    today: date | None = None,
) -> EntitySets:
    """Convenience wrapper: build the fact index and compute all entity sets."""
    return compute_entity_sets(FactIndex(facts), graph, facts.issuer_entity_id(), thresholds, today=today)
