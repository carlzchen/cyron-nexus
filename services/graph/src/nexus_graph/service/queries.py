"""Read-side graph queries with automatic Neo4j -> PG snapshot fallback."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from nexus_common import degrade
from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_contracts.generated.internal import (
    EdgeWithFacts,
    FoundPath,
    GraphBackend,
    NeighborQuery,
    NeighborResult,
    PathQuery,
    PathQueryResult,
    Subgraph,
)
from nexus_graph import repo
from nexus_graph.neo4j_store import get_neo4j_store
from nexus_graph.pg_store import MAX_PG_HOPS, PgStore
from nexus_graph.service.runtime import FALLBACK, call_neo4j
from nexus_graph.service.types import Node, to_graph_edge, to_graph_node, to_path_step


def _rel_type_values(values: Sequence[Any] | None) -> list[str] | None:
    if not values:
        return None
    result: list[str] = []
    for value in values:
        result.append(str(getattr(value, "root", value)))
    return result


def _project_scope(org_id: uuid.UUID, project_id: uuid.UUID) -> tuple[uuid.UUID | None, set[uuid.UUID]]:
    """Load the project (404 when not visible) and its subgraph entity ids."""
    with session_scope(org_id) as session:
        project = repo.get_project(session, project_id)
        if project is None:
            raise NexusError("PROJECT_NOT_FOUND", f"project {project_id} not found")
        facts = repo.active_project_facts(session, project_id)
        return project.issuer_entity_id, repo.project_entity_ids(session, project, facts=facts)


def _require_entities(entity_ids: Sequence[uuid.UUID], allowed: set[uuid.UUID]) -> None:
    for entity_id in entity_ids:
        if entity_id not in allowed:
            raise NexusError("ENTITY_NOT_FOUND", f"entity {entity_id} is not in this project subgraph")


def _sql_store() -> PgStore:
    return PgStore()


def subgraph(*, org_id: uuid.UUID, project_id: uuid.UUID, depth: int, include_weak: bool) -> Subgraph:
    issuer_id, entity_ids = _project_scope(org_id, project_id)
    if not entity_ids:
        return Subgraph(nodes=[], edges=[], backend=GraphBackend.model_validate("neo4j"), truncated=False)

    neo = get_neo4j_store()
    pg = _sql_store()
    started = call_neo4j(
        lambda: neo.subgraph(
            org_id=org_id,
            start_ids=entity_ids,
            depth=depth,
            include_weak=include_weak,
        )
    )
    if started is FALLBACK:
        effective_depth = min(depth, MAX_PG_HOPS)
        nodes, edges, truncated = pg.subgraph(
            org_id=org_id,
            start_ids=entity_ids,
            depth=effective_depth,
            include_weak=include_weak,
            issuer_id=issuer_id,
        )
        backend = "pg_snapshot"
        truncated = truncated or depth > MAX_PG_HOPS
        if depth > MAX_PG_HOPS:
            degrade.note(3, "pg_snapshot limits subgraph depth to 2")
    else:
        nodes, edges, truncated = started
        backend = "neo4j"
    from nexus_graph.service.ubo_graph import _reconcile_kyb_registry

    original_count = len(edges)
    edges, _ = _reconcile_kyb_registry(org_id, project_id, nodes, edges)
    if len(edges) != original_count:
        connected = {edge.src for edge in edges} | {edge.dst for edge in edges} | entity_ids
        nodes = [node for node in nodes if node.id in connected]
    return Subgraph(
        nodes=[to_graph_node(node) for node in nodes],
        edges=[to_graph_edge(edge) for edge in edges],
        backend=GraphBackend.model_validate(backend),
        truncated=truncated,
    )


def find_paths(*, org_id: uuid.UUID, query: PathQuery) -> PathQueryResult:
    issuer_id, entity_ids = _project_scope(org_id, query.project_id)
    sources = [uuid.UUID(str(value)) for value in query.sources]
    targets = [uuid.UUID(str(value)) for value in query.targets]
    _require_entities(sources, entity_ids)
    _require_entities(targets, entity_ids)
    rel_types = _rel_type_values(query.rel_types)
    include_weak = bool(query.include_weak)
    exclude = [uuid.UUID(str(value)) for value in (query.exclude_entities or ())]
    limit = int(query.limit or 50)
    max_hops = int(query.max_hops)

    neo = get_neo4j_store()
    pg = _sql_store()
    started = call_neo4j(
        lambda: neo.find_paths(
            org_id=org_id,
            sources=sources,
            targets=targets,
            max_hops=max_hops,
            rel_types=rel_types,
            include_weak=include_weak,
            exclude_entities=exclude,
            limit=limit,
        )
    )
    if started is FALLBACK:
        paths, nodes, truncated = pg.find_paths(
            org_id=org_id,
            sources=sources,
            targets=targets,
            max_hops=max_hops,
            rel_types=rel_types,
            include_weak=include_weak,
            exclude_entities=exclude,
            limit=limit,
            issuer_id=issuer_id,
        )
        backend = "pg_snapshot"
        if max_hops > MAX_PG_HOPS:
            degrade.note(3, "pg_snapshot limits paths to 2 hops")
    else:
        paths, nodes, truncated = started
        backend = "neo4j"

    from nexus_graph.service.ubo_graph import _reconcile_kyb_registry

    all_edges = [edge for steps in paths for edge in steps]
    current_edges, _ = _reconcile_kyb_registry(org_id, query.project_id, list(nodes.values()), all_edges)
    current_keys = {edge.edge_key for edge in current_edges}
    if any(edge.edge_key not in current_keys for edge in all_edges):
        truncated = True
    found: list[FoundPath] = []
    source_set = set(sources)
    target_set = set(targets)
    for steps in paths:
        if not steps or any(step.edge_key not in current_keys for step in steps):
            continue
        first = steps[0]
        last = steps[-1]
        source = first.src if first.src in source_set else first.dst
        target = last.dst if last.dst in target_set else last.src
        found.append(
            FoundPath(
                source=source,
                target=target,
                hops=len(steps),
                steps=[to_path_step(step, nodes) for step in steps],
            )
        )
    return PathQueryResult(paths=found, backend=GraphBackend.model_validate(backend), truncated=truncated)


def neighbors(*, org_id: uuid.UUID, query: NeighborQuery) -> NeighborResult:
    issuer_id, entity_ids = _project_scope(org_id, query.project_id)
    requested = [uuid.UUID(str(value)) for value in query.entity_ids]
    _require_entities(requested, entity_ids)
    rel_types = _rel_type_values(query.rel_types)
    include_weak = bool(query.include_weak)

    neo = get_neo4j_store()
    pg = _sql_store()
    started = call_neo4j(
        lambda: neo.neighbors(
            org_id=org_id,
            entity_ids=requested,
            rel_types=rel_types,
            include_weak=include_weak,
        )
    )
    if started is FALLBACK:
        nodes, edges = pg.neighbors(
            org_id=org_id,
            entity_ids=requested,
            rel_types=rel_types,
            include_weak=include_weak,
            issuer_id=issuer_id,
        )
        backend = "pg_snapshot"
    else:
        nodes, edges = started
        backend = "neo4j"
    from nexus_graph.service.ubo_graph import _reconcile_kyb_registry

    original_count = len(edges)
    edges, _ = _reconcile_kyb_registry(org_id, query.project_id, nodes, edges)
    if len(edges) != original_count:
        connected = {edge.src for edge in edges} | {edge.dst for edge in edges} | set(requested)
        nodes = [node for node in nodes if node.id in connected]
    return NeighborResult(
        edges=[to_graph_edge(edge) for edge in edges],
        nodes=[to_graph_node(node) for node in nodes],
        backend=GraphBackend.model_validate(backend),
    )


def get_edge(*, org_id: uuid.UUID, project_id: uuid.UUID, edge_key: str) -> EdgeWithFacts:
    _, entity_ids = _project_scope(org_id, project_id)
    edge = _sql_store().get_edge(org_id=org_id, edge_key=edge_key)
    if edge is None:
        raise NexusError("EDGE_NOT_FOUND", f"edge {edge_key} not found")
    if edge.src not in entity_ids or edge.dst not in entity_ids:
        raise NexusError("EDGE_NOT_FOUND", f"edge {edge_key} is not in this project subgraph")
    from nexus_graph.service.ubo_graph import _reconcile_kyb_registry

    with session_scope(org_id) as session:
        entities = repo.entities_by_ids(session, [edge.src, edge.dst])
        nodes = [
            Node(id=item.id, kind=item.kind, name=item.name, uscc=item.uscc, org_id=item.org_id)
            for item in entities.values()
        ]
    current, _ = _reconcile_kyb_registry(org_id, project_id, nodes, [edge])
    if not current:
        raise NexusError("EDGE_NOT_FOUND", f"edge {edge_key} is no longer current")
    return EdgeWithFacts(edge=to_graph_edge(edge), fact_ids=list(edge.fact_ids))


def graph_nodes(nodes: Sequence[Node]) -> list[dict[str, Any]]:
    """Testing/diagnostic helper kept small so stores can be inspected without FastAPI."""
    return [to_graph_node(node).model_dump(mode="json") for node in nodes]
