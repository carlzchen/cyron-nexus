"""Cross-company issuer lookup (US-09).

Starting from one entity, find every issuer reachable within ``max_hops`` undirected
strong edges and return the shortest path to each issuer.  Only the public graph plus
the caller's own organisation is visible: Neo4j applies the visibility filter itself,
the PG snapshot relies on RLS, and the project catalogue is scoped to ``org_id``.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy import select

from nexus_common import degrade
from nexus_common.db import session_scope
from nexus_common.errors import NexusError
from nexus_common.models import Entity, Project
from nexus_contracts.generated.internal import (
    CrossIssuerQuery,
    CrossIssuerResult,
    EntityRef,
    GraphBackend,
    IssuerPath,
)
from nexus_graph.neo4j_store import get_neo4j_store
from nexus_graph.pg_store import MAX_PG_HOPS, PgStore
from nexus_graph.service.runtime import FALLBACK, call_neo4j
from nexus_graph.service.types import Edge, GraphStore, to_graph_edge

DEFAULT_MAX_HOPS = 3
DEFAULT_LIMIT = 20


@dataclass(frozen=True)
class IssuerProject:
    """One ``projects`` row whose issuer is a graph entity."""

    project_id: uuid.UUID
    issuer_id: uuid.UUID
    issuer_name: str
    issuer_kind: str = "company"
    issuer_uscc: str | None = None
    org_id: uuid.UUID | None = None
    is_deleted: int = 0


class IssuerCatalog(Protocol):
    """Project lookup used by :func:`find_issuers` (injectable in unit tests)."""

    def issuer_projects(self, root_id: uuid.UUID) -> list[IssuerProject]: ...


class DbIssuerCatalog:
    """Default catalogue: visible projects of the caller's organisation."""

    def __init__(self, org_id: uuid.UUID) -> None:
        self.org_id = org_id

    def issuer_projects(self, root_id: uuid.UUID) -> list[IssuerProject]:
        with session_scope(self.org_id) as session:
            root = session.scalars(select(Entity).where(Entity.id == root_id, Entity.is_deleted == 0)).first()
            if root is None:
                raise NexusError("ENTITY_NOT_FOUND", f"entity {root_id} not found")

            rows = session.execute(
                select(Project.id, Project.org_id, Project.is_deleted, Entity)
                .join(Entity, Entity.id == Project.issuer_entity_id)
                .where(
                    Project.is_deleted == 0,
                    Project.issuer_entity_id.is_not(None),
                    Entity.is_deleted == 0,
                )
            ).all()

        return [
            IssuerProject(
                project_id=project_id,
                issuer_id=issuer.id,
                issuer_name=issuer.name,
                issuer_kind=issuer.kind,
                issuer_uscc=issuer.uscc,
                org_id=row_org_id,
                is_deleted=is_deleted,
            )
            for project_id, row_org_id, is_deleted, issuer in rows
        ]


def _visible(target: IssuerProject, org_id: uuid.UUID) -> bool:
    if target.is_deleted:
        return False
    return target.org_id is None or target.org_id == org_id


def _entity_ref(target: IssuerProject) -> EntityRef:
    return EntityRef.model_validate(
        {
            "id": target.issuer_id,
            "kind": target.issuer_kind,
            "name": target.issuer_name,
            "uscc": target.issuer_uscc,
        }
    )


def _paths_for(
    store: GraphStore,
    *,
    org_id: uuid.UUID,
    root_id: uuid.UUID,
    issuer_ids: Sequence[uuid.UUID],
    max_hops: int,
    include_weak: bool,
) -> dict[uuid.UUID, list[Edge]]:
    """Shortest path per issuer (one store query per issuer keeps the result deterministic)."""
    found: dict[uuid.UUID, list[Edge]] = {}
    for issuer_id in issuer_ids:
        paths, _, _ = store.find_paths(
            org_id=org_id,
            sources=[root_id],
            targets=[issuer_id],
            max_hops=max_hops,
            rel_types=None,
            include_weak=include_weak,
            exclude_entities=(),
            limit=1,
        )
        if paths:
            found[issuer_id] = paths[0]
    return found


def _resolve_paths(
    *,
    org_id: uuid.UUID,
    root_id: uuid.UUID,
    issuer_ids: Sequence[uuid.UUID],
    max_hops: int,
    include_weak: bool,
    store: GraphStore | None,
) -> tuple[dict[uuid.UUID, list[Edge]], str, bool]:
    """Run the lookup on the requested store, degrading to the PG snapshot when needed."""
    if not issuer_ids:
        return {}, "neo4j", False

    if store is not None:
        backend = store.backend
        effective_hops = min(max_hops, MAX_PG_HOPS) if backend == "pg_snapshot" else max_hops
        found = _paths_for(
            store,
            org_id=org_id,
            root_id=root_id,
            issuer_ids=issuer_ids,
            max_hops=effective_hops,
            include_weak=include_weak,
        )
        capped = backend == "pg_snapshot" and max_hops > MAX_PG_HOPS
        if capped:
            degrade.note(3, "pg_snapshot limits cross-issuer hops to 2")
        return found, backend, capped

    neo = get_neo4j_store()
    started = call_neo4j(
        lambda: _paths_for(
            neo,
            org_id=org_id,
            root_id=root_id,
            issuer_ids=issuer_ids,
            max_hops=max_hops,
            include_weak=include_weak,
        )
    )
    if started is FALLBACK:
        effective_hops = min(max_hops, MAX_PG_HOPS)
        found = _paths_for(
            PgStore(),
            org_id=org_id,
            root_id=root_id,
            issuer_ids=issuer_ids,
            max_hops=effective_hops,
            include_weak=include_weak,
        )
        capped = max_hops > MAX_PG_HOPS
        if capped:
            degrade.note(3, "pg_snapshot limits cross-issuer hops to 2")
        return found, "pg_snapshot", capped

    return started, "neo4j", False


def find_issuers(
    query: CrossIssuerQuery,
    *,
    org_id: uuid.UUID,
    store: GraphStore | None = None,
    catalog: IssuerCatalog | None = None,
) -> CrossIssuerResult:
    """Return the issuers reachable from ``query.entity_id`` and their shortest paths."""
    projects = (catalog or DbIssuerCatalog(org_id)).issuer_projects(query.entity_id)
    targets = [target for target in projects if _visible(target, org_id)]

    # One entry per issuer: "同一发行人取最短路径" even when several projects share it.
    by_issuer: dict[uuid.UUID, IssuerProject] = {}
    for target in sorted(targets, key=lambda item: (str(item.issuer_id), str(item.project_id))):
        by_issuer.setdefault(target.issuer_id, target)

    root_id = query.entity_id
    root_target = by_issuer.pop(root_id, None)
    other_ids = sorted(by_issuer, key=str)
    max_hops = int(query.max_hops or DEFAULT_MAX_HOPS)
    limit = int(query.limit or DEFAULT_LIMIT)

    paths, backend, capped = _resolve_paths(
        org_id=org_id,
        root_id=root_id,
        issuer_ids=other_ids,
        max_hops=max_hops,
        include_weak=bool(query.include_weak),
        store=store,
    )

    found: list[IssuerPath] = []
    if root_target is not None:
        found.append(
            IssuerPath(
                project_id=root_target.project_id,
                issuer=_entity_ref(root_target),
                hops=0,
                path=[],
            )
        )
    for issuer_id in other_ids:
        edges = paths.get(issuer_id)
        target = by_issuer[issuer_id]
        if edges is None:
            continue
        found.append(
            IssuerPath(
                project_id=target.project_id,
                issuer=_entity_ref(target),
                hops=len(edges),
                path=[to_graph_edge(edge) for edge in edges],
            )
        )

    found.sort(key=lambda item: (item.hops, item.issuer.name, str(item.issuer.id)))
    truncated = capped or len(found) > limit
    return CrossIssuerResult(
        issuers=found[:limit],
        backend=GraphBackend.model_validate(backend),
        truncated=truncated,
    )
