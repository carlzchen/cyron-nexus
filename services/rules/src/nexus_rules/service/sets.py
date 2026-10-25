"""Entity sets and read ports for the rule engine (plan.md T12, services/rules/README.md).

Everything in this module is pure: facts and graph edges are supplied through the
``FactsPort`` / ``GraphPort`` protocols. The concrete adapters (Postgres, graph HTTP) live in
T19; the unit tests use in-memory fakes.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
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


class GraphPort(Protocol):
    def find_paths(self, query: PathQuery) -> PathQueryResult: ...

    def neighbors(self, query: NeighborQuery) -> NeighborResult: ...


class FactIndex:
    """Verified facts grouped by kind, fetched lazily and cached for one engine run."""

    def __init__(self, port: FactsPort) -> None:
        self._port = port
        self._cache: dict[str, tuple[FactView, ...]] = {}

    def all(self, kind: str) -> tuple[FactView, ...]:
        if kind not in self._cache:
            self._cache[kind] = tuple(self._port.facts(kind))
        return self._cache[kind]

    def verified(self, kind: str) -> tuple[FactView, ...]:
        return tuple(fact for fact in self.all(kind) if fact.verified)

    def has_verified(self, kind: str) -> bool:
        return bool(self.verified(kind))

    def verified_many(self, kinds: Iterable[str]) -> list[FactView]:
        out: list[FactView] = []
        for kind in kinds:
            out.extend(self.verified(kind))
        return out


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


def _shareholders(index: FactIndex, issuer: UUID, minimum: Decimal) -> frozenset[UUID]:
    """Direct and indirect holders of the issuer at or above ``shareholder_min_ratio``.

    Each fact's ratio is multiplied along the ownership chain. A missing ratio is kept (the
    prospectus did not state it, which is not evidence of being below the threshold). Companies
    already expanded are not expanded again, so circular holdings terminate.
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

    holders: set[UUID] = set()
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
            if effective is not None and effective < minimum:
                continue
            holders.add(holder)
            if holder not in expanded:
                expanded.add(holder)
                queue.append((holder, effective))
    return frozenset(holders)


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


def compute_entity_sets(
    index: FactIndex,
    graph: GraphPort,
    issuer: UUID,
    thresholds: Mapping[str, Any] | None = None,
) -> EntitySets:
    """Compute README#实体集合 for one project."""
    minimum = threshold_decimal(thresholds or {}, "shareholder_min_ratio")
    group = _issuer_group(index, issuer)
    shareholders = _shareholders(index, issuer, minimum)
    officers = _officers(index, group)
    disclosed = _disclosed(index, group)
    controlled = _controlled_by_controller(index, graph, group)

    customers = {
        entity
        for fact in index.verified("top_customer")
        for entity in [counterparty_id(fact, group)]
        if entity is not None
    }
    suppliers = {
        entity
        for fact in index.verified("top_supplier")
        for entity in [counterparty_id(fact, group)]
        if entity is not None
    }

    issuer_side = {issuer} | set(shareholders) | set(officers) | set(controlled)
    return EntitySets(
        issuer=frozenset({issuer}),
        shareholders=shareholders,
        officers=officers,
        disclosed_related_parties=disclosed,
        controlled_by_controller=controlled,
        issuer_side=frozenset(issuer_side),
        customers=frozenset(customers),
        suppliers=frozenset(suppliers),
        counterparties=frozenset(customers | suppliers),
        subsidiaries=frozenset(group - {issuer}),
    )


def build_entity_sets(
    facts: FactsPort,
    graph: GraphPort,
    thresholds: Mapping[str, Any] | None = None,
) -> EntitySets:
    """Convenience wrapper: build the fact index and compute all entity sets."""
    return compute_entity_sets(FactIndex(facts), graph, facts.issuer_entity_id(), thresholds)
