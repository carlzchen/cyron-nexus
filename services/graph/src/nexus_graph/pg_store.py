"""Postgres graph snapshot (L3 fallback).

Paths are found with a recursive CTE capped at two hops (plan.md T18); subgraph/neighbour
lookups use the same `graph_edges` snapshot and therefore keep working while Neo4j is down.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable, Sequence
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from nexus_common.db import session_scope
from nexus_common.models import Entity, GraphEdge
from nexus_graph import repo
from nexus_graph.service.types import Edge, Node

MAX_PG_HOPS = 2
NODE_LIMIT = 500


def _edge_from_row(row: GraphEdge) -> Edge:
    return Edge(
        edge_key=row.edge_key,
        src=row.src_entity_id,
        dst=row.dst_entity_id,
        rel_type=row.rel_type,
        strength=row.strength,
        provider=row.provider,
        props=dict(row.props or {}),
        fact_ids=tuple(row.fact_ids or ()),
        as_of=row.as_of,
        org_id=row.org_id,
    )


def _node_from_entity(entity: Entity, issuer_id: uuid.UUID | None) -> Node:
    return Node(
        id=entity.id,
        kind=entity.kind,
        name=entity.name,
        uscc=entity.uscc,
        org_id=entity.org_id,
        is_issuer=entity.id == issuer_id,
    )


def _load_nodes(
    session: Session, ids: Iterable[uuid.UUID], issuer_id: uuid.UUID | None
) -> dict[uuid.UUID, Node]:
    entities = repo.entities_by_ids(session, ids)
    return {entity_id: _node_from_entity(entity, issuer_id) for entity_id, entity in entities.items()}


def _matches(
    edge: GraphEdge,
    *,
    rel_types: Sequence[str] | None,
    include_weak: bool,
) -> bool:
    if not include_weak and edge.strength == "weak":
        return False
    return rel_types is None or edge.rel_type in rel_types


class PgStore:
    backend = "pg_snapshot"

    def upsert_graph(self, nodes: Iterable[Node], edges: Sequence[Edge]) -> None:
        """Write the snapshot only (used when a caller explicitly wants no Neo4j I/O)."""
        del nodes
        scopes: dict[uuid.UUID | None, list[Edge]] = defaultdict(list)
        for edge in edges:
            scopes[edge.org_id].append(edge)
        for scope, scope_edges in scopes.items():
            with session_scope(scope) as session:
                for edge in scope_edges:
                    repo.upsert_edge(
                        session,
                        edge_key=edge.edge_key,
                        src=edge.src,
                        dst=edge.dst,
                        rel_type=edge.rel_type,
                        strength=edge.strength,
                        props=edge.props,
                        fact_ids=edge.fact_ids,
                        provider=edge.provider,
                        org_id=edge.org_id,
                        as_of=edge.as_of,
                    )

    def subgraph(
        self,
        *,
        org_id: uuid.UUID,
        start_ids: Iterable[uuid.UUID],
        depth: int,
        include_weak: bool,
        issuer_id: uuid.UUID | None = None,
        rel_types: Sequence[str] | None = None,
        node_limit: int = NODE_LIMIT,
    ) -> tuple[list[Node], list[Edge], bool]:
        starts = list(dict.fromkeys(start_ids))
        if not starts:
            return [], [], False
        with session_scope(org_id) as session:
            edges = repo.visible_edges(session)
            edges = [edge for edge in edges if _matches(edge, rel_types=rel_types, include_weak=include_weak)]
            adjacency: dict[uuid.UUID, list[GraphEdge]] = defaultdict(list)
            for edge in edges:
                adjacency[edge.src_entity_id].append(edge)
                adjacency[edge.dst_entity_id].append(edge)

            seen: set[uuid.UUID] = set(starts)
            frontier: set[uuid.UUID] = set(starts)
            for _ in range(max(0, depth)):
                next_frontier: set[uuid.UUID] = set()
                for node_id in frontier:
                    for edge in adjacency.get(node_id, ()):
                        other = edge.dst_entity_id if edge.src_entity_id == node_id else edge.src_entity_id
                        if other not in seen:
                            seen.add(other)
                            next_frontier.add(other)
                if not next_frontier:
                    break
                frontier = next_frontier

            ordered = list(dict.fromkeys(starts))
            ordered.extend(sorted((node_id for node_id in seen if node_id not in ordered), key=str))
            truncated = len(ordered) > node_limit
            kept_ids = set(ordered[:node_limit])
            kept_edges = [
                edge for edge in edges if edge.src_entity_id in kept_ids and edge.dst_entity_id in kept_ids
            ]
            nodes = _load_nodes(session, kept_ids, issuer_id)
        return (
            sorted(nodes.values(), key=lambda node: str(node.id)),
            sorted((_edge_from_row(edge) for edge in kept_edges), key=lambda edge: edge.edge_key),
            truncated,
        )

    def find_paths(
        self,
        *,
        org_id: uuid.UUID,
        sources: Sequence[uuid.UUID],
        targets: Sequence[uuid.UUID],
        max_hops: int,
        rel_types: Sequence[str] | None,
        include_weak: bool,
        exclude_entities: Sequence[uuid.UUID],
        limit: int,
        issuer_id: uuid.UUID | None = None,
    ) -> tuple[list[list[Edge]], dict[uuid.UUID, Node], bool]:
        effective_hops = min(max_hops, MAX_PG_HOPS)
        source_list = list(sources)
        target_list = list(targets)
        exclude = list(exclude_entities)
        sql = text(
            """
            WITH RECURSIVE walk AS (
                SELECT e.id AS edge_id,
                       CASE WHEN e.src_entity_id = ANY(CAST(:sources AS uuid[]))
                            THEN e.src_entity_id ELSE e.dst_entity_id END AS start_id,
                       CASE WHEN e.src_entity_id = ANY(CAST(:sources AS uuid[]))
                            THEN e.dst_entity_id ELSE e.src_entity_id END AS last_id,
                       ARRAY[e.id] AS edge_ids,
                       1 AS hops
                  FROM graph_edges e
                 WHERE e.is_deleted = 0
                   AND (e.src_entity_id = ANY(CAST(:sources AS uuid[]))
                        OR e.dst_entity_id = ANY(CAST(:sources AS uuid[])))
                   AND (e.org_id IS NULL OR e.org_id = CAST(:org AS uuid))
                   AND (:include_weak OR e.strength <> 'weak')
                   AND (CAST(:rel_types AS text[]) IS NULL
                        OR e.rel_type = ANY(CAST(:rel_types AS text[])))
                UNION ALL
                SELECT e.id,
                       w.start_id,
                       CASE WHEN e.src_entity_id = w.last_id
                            THEN e.dst_entity_id ELSE e.src_entity_id END AS last_id,
                       w.edge_ids || e.id,
                       w.hops + 1
                  FROM walk w
                  JOIN graph_edges e
                    ON e.is_deleted = 0
                   AND (e.src_entity_id = w.last_id OR e.dst_entity_id = w.last_id)
                 WHERE w.hops < :max_hops
                   AND NOT (e.id = ANY(w.edge_ids))
                   AND NOT (w.last_id = ANY(CAST(:exclude AS uuid[])))
                   AND (
                        (CASE WHEN e.src_entity_id = w.last_id
                              THEN e.dst_entity_id ELSE e.src_entity_id END)
                            = ANY(CAST(:targets AS uuid[]))
                     OR NOT (
                        (CASE WHEN e.src_entity_id = w.last_id
                              THEN e.dst_entity_id ELSE e.src_entity_id END)
                            = ANY(CAST(:exclude AS uuid[]))
                        )
                   )
                   AND (e.org_id IS NULL OR e.org_id = CAST(:org AS uuid))
                   AND (:include_weak OR e.strength <> 'weak')
                   AND (CAST(:rel_types AS text[]) IS NULL
                        OR e.rel_type = ANY(CAST(:rel_types AS text[])))
            )
            SELECT edge_ids, start_id, last_id, hops
              FROM walk
             WHERE last_id = ANY(CAST(:targets AS uuid[]))
             ORDER BY hops, start_id, last_id
             LIMIT :limit
            """
        )
        with session_scope(org_id) as session:
            rows: list[Any] = list(
                session.execute(
                    sql,
                    {
                        "sources": source_list,
                        "targets": target_list,
                        "org": org_id,
                        "include_weak": include_weak,
                        "rel_types": list(rel_types) if rel_types else None,
                        "exclude": exclude,
                        "max_hops": effective_hops,
                        "limit": limit + 1,
                    },
                ).mappings()
            )
        edge_ids = {edge_id for row in rows for edge_id in row["edge_ids"]}
        with session_scope(org_id) as session:
            edge_rows = (
                {
                    row.id: row
                    for row in session.scalars(
                        select(GraphEdge).where(GraphEdge.id.in_(edge_ids), GraphEdge.is_deleted == 0)
                    ).all()
                }
                if edge_ids
                else {}
            )
            nodes: dict[uuid.UUID, Node] = {}
            paths: list[list[Edge]] = []
            for row in rows[:limit]:
                current = row["start_id"]
                steps: list[Edge] = []
                edge_seq = row["edge_ids"]
                for edge_id in edge_seq:
                    edge_row = edge_rows.get(edge_id)
                    if edge_row is None:
                        break
                    edge = _edge_from_row(edge_row)
                    if edge.src == current:
                        current = edge.dst
                    elif edge.dst == current:
                        current = edge.src
                    else:
                        break
                    steps.append(edge)
                else:
                    paths.append(steps)
            wanted = {edge.src for steps in paths for edge in steps}
            wanted.update(edge.dst for steps in paths for edge in steps)
            nodes = _load_nodes(session, wanted, issuer_id)
        return paths, nodes, len(rows) > limit or max_hops > MAX_PG_HOPS

    def neighbors(
        self,
        *,
        org_id: uuid.UUID,
        entity_ids: Sequence[uuid.UUID],
        rel_types: Sequence[str] | None,
        include_weak: bool,
        issuer_id: uuid.UUID | None = None,
    ) -> tuple[list[Node], list[Edge]]:
        requested = list(dict.fromkeys(entity_ids))
        with session_scope(org_id) as session:
            rows = repo.visible_edges(session, touching=requested)
            rows = [edge for edge in rows if _matches(edge, rel_types=rel_types, include_weak=include_weak)]
            node_ids = set(requested)
            for edge in rows:
                node_ids.add(edge.src_entity_id)
                node_ids.add(edge.dst_entity_id)
            nodes = _load_nodes(session, node_ids, issuer_id)
        return (
            sorted(nodes.values(), key=lambda node: str(node.id)),
            sorted((_edge_from_row(edge) for edge in rows), key=lambda edge: edge.edge_key),
        )

    def get_edge(self, *, org_id: uuid.UUID, edge_key: str) -> Edge | None:
        with session_scope(org_id) as session:
            row = repo.edge_by_key(session, edge_key)
            if row is None:
                return None
            return _edge_from_row(row)
