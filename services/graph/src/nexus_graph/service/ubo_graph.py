"""Ultimate-beneficial-owner traversal (US-18, ``POST /internal/graph/projects/{id}/ubo``).

Walk ``HOLDS`` edges backwards (holder -> held company), multiply the ratios along each
path, sum the same natural person's paths, and stop when a company repeats on the current
path (circular shareholding).  A company with no known holder marks the result incomplete
while keeping every owner already computed.
"""

from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from nexus_common import degrade
from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_contracts.generated.internal import UboGraphResult, UboOwner, UboQuery
from nexus_graph import repo
from nexus_graph.neo4j_store import get_neo4j_store
from nexus_graph.pg_store import MAX_PG_HOPS, PgStore
from nexus_graph.service.runtime import FALLBACK, call_neo4j
from nexus_graph.service.types import Edge, GraphStore, Node

DEFAULT_MAX_HOPS = 10


def _edge_ratio(edge: Edge) -> Decimal | None:
    raw: Any = edge.props.get("ratio")
    if isinstance(raw, Mapping):
        raw = raw.get("value")
    if raw is None:
        return None
    try:
        return Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return None


def _ratio_text(edge: Edge) -> str | None:
    ratio = _edge_ratio(edge)
    return None if ratio is None else str(ratio)


def _edge_path(edge: Edge) -> dict[str, Any]:
    return {
        "edge_key": edge.edge_key,
        "rel_type": edge.rel_type,
        "src": str(edge.src),
        "dst": str(edge.dst),
        "ratio": _ratio_text(edge),
        "provider": edge.provider,
        "fact_ids": [str(fact_id) for fact_id in edge.fact_ids],
    }


def _as_of_key(edge: Edge) -> str:
    """ISO date sorting key; undated edges lose to dated ones for the same holder pair."""
    return edge.as_of.isoformat() if edge.as_of is not None else ""


@dataclass
class _AccumulatedOwner:
    entity_id: uuid.UUID
    name: str
    ratio: Decimal
    best_ratio: Decimal
    path: list[dict[str, Any]]


def compute_owners(
    *,
    nodes: Sequence[Node],
    edges: Sequence[Edge],
    root_entity_id: uuid.UUID,
    max_hops: int = DEFAULT_MAX_HOPS,
    truncated: bool = False,
) -> tuple[list[UboOwner], bool, bool, dict[str, int]]:
    """Pure traversal over one visible subgraph.

    Returns ``(owners, incomplete, cycles_truncated, layers)``; ``layers`` is the
    provider -> traversed-edge count used by the rules service's coverage report.
    """
    nodes_by_id = {node.id: node for node in nodes}
    root = nodes_by_id.get(root_entity_id)
    if root is None:
        raise NexusError("ENTITY_NOT_FOUND", f"entity {root_entity_id} not found")

    holders: dict[uuid.UUID, list[Edge]] = defaultdict(list)
    latest: dict[tuple[uuid.UUID, uuid.UUID], Edge] = {}
    for edge in edges:
        if edge.rel_type != "HOLDS" or edge.strength == "weak":
            continue
        key = (edge.src, edge.dst)
        previous = latest.get(key)
        if previous is None or _as_of_key(edge) >= _as_of_key(previous):
            latest[key] = edge
    for edge in latest.values():
        holders[edge.dst].append(edge)

    owners: dict[str, _AccumulatedOwner] = {}
    layers: Counter[str] = Counter()
    incomplete = bool(truncated)
    cycles_truncated = False

    if root.kind == "person":
        return (
            [
                UboOwner(
                    person_entity_id=root.id,
                    person_name=root.name,
                    ratio="1",
                    path=[],
                    incomplete=incomplete,
                )
            ],
            incomplete,
            cycles_truncated,
            {},
        )

    def add_owner(node: Node, ratio: Decimal, path: list[Edge]) -> None:
        key = str(node.id)
        payload = [_edge_path(edge) for edge in path]
        existing = owners.get(key)
        if existing is None:
            owners[key] = _AccumulatedOwner(
                entity_id=node.id,
                name=node.name,
                ratio=ratio,
                best_ratio=ratio,
                path=payload,
            )
            return
        existing.ratio += ratio
        if ratio > existing.best_ratio:
            existing.best_ratio = ratio
            existing.path = payload

    def walk(
        company_id: uuid.UUID,
        ratio: Decimal,
        path: list[Edge],
        depth: int,
        path_ids: frozenset[uuid.UUID],
    ) -> None:
        nonlocal cycles_truncated, incomplete
        holder_edges = holders.get(company_id, [])
        if not holder_edges:
            # "某一层查不到股东" - keep what was computed, but flag the gap.
            incomplete = True
            return
        if depth >= max_hops:
            incomplete = True
            return

        for edge in holder_edges:
            layers[edge.provider] += 1
            edge_ratio = _edge_ratio(edge)
            if edge_ratio is None:
                incomplete = True
                continue

            holder_id = edge.src
            if holder_id in path_ids:
                cycles_truncated = True
                continue

            holder = nodes_by_id.get(holder_id)
            if holder is None:
                incomplete = True
                continue

            next_ratio = ratio * edge_ratio
            next_path = [*path, edge]
            if holder.kind == "company":
                walk(
                    holder_id,
                    next_ratio,
                    next_path,
                    depth + 1,
                    path_ids | {holder_id},
                )
            else:
                # Persons, trusts and funds are terminal owners.
                add_owner(holder, next_ratio, next_path)

    walk(root_entity_id, Decimal(1), [], 0, frozenset({root_entity_id}))

    ordered = sorted(owners.values(), key=lambda owner: (-owner.ratio, owner.name, str(owner.entity_id)))
    result = [
        UboOwner(
            person_entity_id=owner.entity_id,
            person_name=owner.name,
            ratio=str(owner.ratio),
            path=owner.path,
            incomplete=False,
        )
        for owner in ordered
    ]
    return result, incomplete, cycles_truncated, dict(layers)


def _load_project_entities(org_id: uuid.UUID, project_id: uuid.UUID) -> set[uuid.UUID]:
    with session_scope(org_id) as session:
        project = repo.get_project(session, project_id)
        if project is None:
            raise NexusError("PROJECT_NOT_FOUND", f"project {project_id} not found")
        return repo.project_entity_ids(session, project)


def _load_root_node(org_id: uuid.UUID, root_id: uuid.UUID) -> Node:
    with session_scope(org_id) as session:
        entity = repo.entities_by_ids(session, [root_id]).get(root_id)
    if entity is None:
        raise NexusError("ENTITY_NOT_FOUND", f"entity {root_id} not found")
    return Node(
        id=entity.id,
        kind=entity.kind,
        name=entity.name,
        uscc=entity.uscc,
        org_id=entity.org_id,
    )


def _load_subgraph(
    *,
    org_id: uuid.UUID,
    root_id: uuid.UUID,
    max_hops: int,
    store: GraphStore | None,
) -> tuple[list[Node], list[Edge], bool]:
    if store is not None:
        backend = store.backend
        depth = min(max_hops, MAX_PG_HOPS) if backend == "pg_snapshot" else max_hops
        nodes, edges, truncated = store.subgraph(
            org_id=org_id,
            start_ids=[root_id],
            depth=depth,
            include_weak=False,
        )
        if backend == "pg_snapshot" and max_hops > MAX_PG_HOPS:
            truncated = True
            degrade.note(3, "pg_snapshot limits ubo depth to 2")
        return nodes, edges, truncated

    started = call_neo4j(
        lambda: get_neo4j_store().subgraph(
            org_id=org_id,
            start_ids=[root_id],
            depth=max_hops,
            include_weak=False,
        )
    )
    if started is FALLBACK:
        nodes, edges, truncated = PgStore().subgraph(
            org_id=org_id,
            start_ids=[root_id],
            depth=min(max_hops, MAX_PG_HOPS),
            include_weak=False,
        )
        if max_hops > MAX_PG_HOPS:
            truncated = True
            degrade.note(3, "pg_snapshot limits ubo depth to 2")
    else:
        nodes, edges, truncated = started
    return nodes, edges, truncated


def _reconcile_kyb_registry(
    org_id: uuid.UUID, project_id: uuid.UUID, nodes: Sequence[Node], edges: Sequence[Edge]
) -> tuple[list[Edge], bool]:
    """Exclude obsolete registry-only ownership edges and flag missing/partial data."""
    from nexus_graph.service.build import _edges_from_registry
    from nexus_graph.service.registry_shareholders import resolve_shareholder

    companies = {node.id for node in nodes if node.kind == "company"}
    with session_scope(org_id) as session:
        project = repo.get_project(session, project_id)
        if project is None or project.scenario != "kyb":
            return list(edges), False
        registry = repo.registry_facts_for_entities(session, companies)
        entities = repo.entities_by_ids(session, (node.id for node in nodes))
        latest_keys = {
            edge.edge_key
            for edge in _edges_from_registry(session, registry, project=project, entities=entities)
        }
        registry_providers = {"qcc_mcp", "tianyancha_mcp", "akshare", "gleif", "fixture", "document"}
        filtered = [
            edge
            for edge in edges
            if not (
                edge.rel_type == "HOLDS"
                and edge.provider in registry_providers
                and not edge.fact_ids
                and edge.edge_key not in latest_keys
            )
        ]
        incomplete = len(filtered) != len(edges)
        edge_pairs = {
            (edge.src, edge.dst) for edge in filtered if edge.rel_type == "HOLDS" and edge.strength != "weak"
        }
        for fact in registry:
            if fact.fact_kind != "shareholder":
                continue
            # Top-free-float and synthetic fixtures are not complete ownership records.
            if fact.provider in {"akshare", "fixture"}:
                incomplete = True
            holders = (fact.payload or {}).get("holders", [])
            if not isinstance(holders, list) or not holders:
                incomplete = True
                continue
            total = Decimal(0)
            for holder in holders:
                if not isinstance(holder, dict):
                    incomplete = True
                    continue
                raw = holder.get("ratio")
                if isinstance(raw, Mapping):
                    raw = raw.get("value")
                try:
                    ratio = Decimal(str(raw))
                    if not ratio.is_finite() or not Decimal(0) <= ratio <= Decimal(1):
                        raise InvalidOperation
                    total += ratio
                except (InvalidOperation, ValueError, TypeError):
                    incomplete = True
                target = resolve_shareholder(session, project, fact, holder)
                if target is None or (target.id, fact.entity_id) not in edge_pairs:
                    incomplete = True
            if total < Decimal("0.999") or total > Decimal("1.001"):
                incomplete = True
        return filtered, incomplete


def compute_ubo(
    query: UboQuery,
    *,
    org_id: uuid.UUID,
    project_id: uuid.UUID,
    store: GraphStore | None = None,
    project_entity_ids: set[uuid.UUID] | None = None,
) -> UboGraphResult:
    """Compute the beneficial owners of ``query.root_entity_id`` in one project."""
    entity_ids = (
        project_entity_ids if project_entity_ids is not None else _load_project_entities(org_id, project_id)
    )
    root_id = query.root_entity_id
    if root_id not in entity_ids:
        raise NexusError("ENTITY_NOT_FOUND", f"entity {root_id} is not in this project subgraph")

    max_hops = int(query.max_hops or DEFAULT_MAX_HOPS)
    nodes, edges, truncated = _load_subgraph(
        org_id=org_id,
        root_id=root_id,
        max_hops=max_hops,
        store=store,
    )
    if all(node.id != root_id for node in nodes):
        # Neo4j's subgraph MATCH needs at least one relationship; an isolated company
        # still has to be reported as incomplete rather than missing.
        nodes = [*nodes, _load_root_node(org_id, root_id)]
    registry_incomplete = False
    if project_entity_ids is None:
        edges, registry_incomplete = _reconcile_kyb_registry(org_id, project_id, nodes, edges)
    owners, incomplete, cycles_truncated, layers = compute_owners(
        nodes=nodes,
        edges=edges,
        root_entity_id=root_id,
        max_hops=max_hops,
        truncated=truncated,
    )
    incomplete = incomplete or registry_incomplete
    return UboGraphResult(
        root_entity_id=root_id,
        owners=owners,
        incomplete=incomplete,
        cycles_truncated=cycles_truncated,
        layers=layers,
    )


def compute(
    query: UboQuery,
    *,
    org_id: uuid.UUID,
    project_id: uuid.UUID,
    store: GraphStore | None = None,
    project_entity_ids: set[uuid.UUID] | None = None,
) -> UboGraphResult:
    """Contract-shaped alias for :func:`compute_ubo`."""
    return compute_ubo(
        query,
        org_id=org_id,
        project_id=project_id,
        store=store,
        project_entity_ids=project_entity_ids,
    )
