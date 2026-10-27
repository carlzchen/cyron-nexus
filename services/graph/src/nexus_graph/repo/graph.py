"""Database access for the graph service (PG snapshot + project/fact lookup)."""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from datetime import date
from typing import Any

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from nexus_common.context import actor_var
from nexus_common.db import Repository
from nexus_common.documents import superseded_in_project
from nexus_common.models import (
    Entity,
    EntityAlias,
    Fact,
    GraphEdge,
    Project,
    ProjectDocument,
    RegistryFact,
)

VERIFIED_STATUSES = ("verified", "verified_fuzzy")


class ProjectRepo(Repository[Project]):
    model = Project


class EntityRepo(Repository[Entity]):
    model = Entity


class FactRepo(Repository[Fact]):
    model = Fact


class GraphEdgeRepo(Repository[GraphEdge]):
    model = GraphEdge


def get_project(session: Session, project_id: uuid.UUID) -> Project | None:
    return ProjectRepo(session).get(project_id)


def project_documents(session: Session, project_id: uuid.UUID) -> list[uuid.UUID]:
    stmt = select(ProjectDocument.document_id).where(
        ProjectDocument.project_id == project_id,
        ProjectDocument.is_deleted == 0,
    )
    return list(session.scalars(stmt).all())


def project_facts(session: Session, project_id: uuid.UUID, *, include_deleted: bool = False) -> list[Fact]:
    """Facts quoted by the project's documents (public + this org through RLS)."""
    stmt = (
        select(Fact)
        .join(ProjectDocument, ProjectDocument.document_id == Fact.document_id)
        .where(
            ProjectDocument.project_id == project_id,
            ProjectDocument.is_deleted == 0,
        )
    )
    if not include_deleted:
        stmt = stmt.where(Fact.is_deleted == 0)
        stale = superseded_in_project(session, project_id)  # X17: only the latest prospectus version
        if stale:
            stmt = stmt.where(Fact.document_id.not_in(stale))
    return list(session.scalars(stmt).all())


def active_project_facts(session: Session, project_id: uuid.UUID) -> list[Fact]:
    """Facts that participate in rules (verified / verified_fuzzy)."""
    facts = project_facts(session, project_id)
    return [fact for fact in facts if fact.verify_status in VERIFIED_STATUSES]


def entities_by_ids(session: Session, ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, Entity]:
    unique = list(dict.fromkeys(ids))
    if not unique:
        return {}
    rows = session.scalars(select(Entity).where(Entity.id.in_(unique), Entity.is_deleted == 0)).all()
    return {row.id: row for row in rows}


def project_entity_ids(
    session: Session, project: Project, *, facts: Sequence[Fact] | None = None
) -> set[uuid.UUID]:
    """Entities that belong to this project's subgraph.

    Must match what `build_project` writes: issuer + entities referenced by verified facts +
    entities resolved from registry facts attached to those entities.
    """
    ids: set[uuid.UUID] = set()
    if project.issuer_entity_id is not None:
        ids.add(project.issuer_entity_id)
    for fact in facts if facts is not None else active_project_facts(session, project.id):
        if fact.subject_entity_id is not None:
            ids.add(fact.subject_entity_id)
        if fact.object_entity_id is not None:
            ids.add(fact.object_entity_id)
    entities = entities_by_ids(session, ids)
    registry = registry_facts_for_entities(session, entities)
    ids.update(registry_target_entities(session, registry, project=project))
    if project.scenario == "kyb":
        from nexus_graph.service.registry_shareholders import resolve_shareholder

        seen: set[uuid.UUID] = set()
        frontier = set(ids)
        for _ in range(10):
            frontier -= seen
            if not frontier or len(ids) > 1000:
                break
            seen.update(frontier)
            next_frontier: set[uuid.UUID] = set()
            for registry_fact in registry_facts_for_entities(session, frontier):
                if registry_fact.fact_kind != "shareholder":
                    continue
                for holder in (registry_fact.payload or {}).get("holders", []):
                    if not isinstance(holder, dict):
                        continue
                    entity = resolve_shareholder(session, project, registry_fact, holder)
                    if entity is not None:
                        ids.add(entity.id)
                        if entity.kind == "company":
                            next_frontier.add(entity.id)
            frontier = next_frontier
    return ids


def registry_facts_for_entities(session: Session, entity_ids: Iterable[uuid.UUID]) -> list[RegistryFact]:
    ids = list(dict.fromkeys(entity_ids))
    if not ids:
        return []
    # Registry refreshes preserve history; build the graph only from the newest
    # unexpired batch of each fact kind, including every row in that batch.
    latest = (
        select(
            RegistryFact.entity_id.label("entity_id"),
            RegistryFact.fact_kind.label("fact_kind"),
            func.max(RegistryFact.queried_at).label("queried_at"),
        )
        .where(
            RegistryFact.entity_id.in_(ids),
            RegistryFact.is_deleted == 0,
            RegistryFact.valid_until > func.now(),
        )
        .group_by(RegistryFact.entity_id, RegistryFact.fact_kind)
        .subquery()
    )
    stmt = (
        select(RegistryFact)
        .join(
            latest,
            and_(
                RegistryFact.entity_id == latest.c.entity_id,
                RegistryFact.fact_kind == latest.c.fact_kind,
                RegistryFact.queried_at == latest.c.queried_at,
            ),
        )
        .where(RegistryFact.is_deleted == 0, RegistryFact.valid_until > func.now())
    )
    return list(session.scalars(stmt).all())


def registry_mentions(registry: RegistryFact) -> list[tuple[str, str | None]]:
    """Names (and optional unique ids) a registry payload contributes to the graph.

    Shared by `build_project` (target resolution) and `project_entity_ids` (membership
    validation), so registry-derived entities that were written are also queryable.
    """
    payload: dict[str, Any] = registry.payload or {}
    mentions: list[tuple[str, str | None]] = []

    def add(name: Any, uscc: Any = None) -> None:
        if name:
            mentions.append((str(name), str(uscc) if uscc else None))

    if registry.fact_kind == "shareholder":
        for holder in payload.get("holders") or ():
            add(holder.get("holder_name"), holder.get("holder_uscc"))
    elif registry.fact_kind == "officer":
        for officer in payload.get("officers") or ():
            add(officer.get("person_name"))
    elif registry.fact_kind == "investment":
        for investee in payload.get("investees") or ():
            add(investee.get("investee_name"), investee.get("investee_uscc"))
    elif registry.fact_kind == "ubo":
        for owner in payload.get("owners") or ():
            add(owner.get("person_name"))
    elif registry.fact_kind == "parent":
        add(payload.get("parent_name"))
    elif registry.fact_kind == "basic":
        add(payload.get("legal_rep"))
    return mentions


def registry_target_entities(
    session: Session, registry_facts: Iterable[RegistryFact], *, project: Project | None = None
) -> dict[uuid.UUID, Entity]:
    """Resolve every registry mention to an existing visible entity (same rules as build)."""
    targets: dict[uuid.UUID, Entity] = {}
    for registry in registry_facts:
        if project is not None and project.scenario == "kyb" and registry.fact_kind == "shareholder":
            from nexus_graph.service.registry_shareholders import resolve_shareholder

            for holder in (registry.payload or {}).get("holders", []):
                if isinstance(holder, dict):
                    entity = resolve_shareholder(session, project, registry, holder)
                    if entity is not None:
                        targets[entity.id] = entity
            continue
        for name, uscc in registry_mentions(registry):
            entity = resolve_entity(session, name=name, uscc=uscc)
            if entity is not None:
                targets[entity.id] = entity
    return targets


def resolve_entity(
    session: Session,
    *,
    name: str | None = None,
    uscc: str | None = None,
    kind: str | None = None,
) -> Entity | None:
    """Best-effort lookup used to connect registry fact payloads to existing entities."""
    if uscc:
        row = session.scalars(
            select(Entity).where(Entity.uscc == uscc, Entity.is_deleted == 0).limit(1)
        ).first()
        if row is not None:
            return row
    if not name:
        return None
    stmt = select(Entity).where(Entity.name == name, Entity.is_deleted == 0)
    if kind:
        stmt = stmt.where(Entity.kind == kind)
    row = session.scalars(stmt.limit(1)).first()
    if row is not None:
        return row
    alias_stmt = (
        select(Entity)
        .join(EntityAlias, EntityAlias.entity_id == Entity.id)
        .where(EntityAlias.alias == name, EntityAlias.is_deleted == 0, Entity.is_deleted == 0)
    )
    if kind:
        alias_stmt = alias_stmt.where(Entity.kind == kind)
    return session.scalars(alias_stmt.limit(1)).first()


def visible_edges(
    session: Session,
    *,
    touching: Iterable[uuid.UUID] = (),
    keys: Iterable[str] = (),
) -> list[GraphEdge]:
    stmt = select(GraphEdge).where(GraphEdge.is_deleted == 0)
    ids = list(dict.fromkeys(touching))
    if ids:
        stmt = stmt.where(or_(GraphEdge.src_entity_id.in_(ids), GraphEdge.dst_entity_id.in_(ids)))
    key_list = list(dict.fromkeys(keys))
    if key_list:
        stmt = stmt.where(GraphEdge.edge_key.in_(key_list))
    return list(session.scalars(stmt).all())


def edge_by_key(session: Session, edge_key: str) -> GraphEdge | None:
    return session.scalars(
        select(GraphEdge).where(GraphEdge.edge_key == edge_key, GraphEdge.is_deleted == 0)
    ).first()


def upsert_edge(
    session: Session,
    *,
    edge_key: str,
    src: uuid.UUID,
    dst: uuid.UUID,
    rel_type: str,
    strength: str,
    props: dict[str, Any],
    fact_ids: Sequence[uuid.UUID],
    provider: str,
    org_id: uuid.UUID | None,
    as_of: date | None,
) -> GraphEdge:
    actor = actor_var.get()
    values: dict[str, Any] = {
        "edge_key": edge_key,
        "src_entity_id": src,
        "dst_entity_id": dst,
        "rel_type": rel_type,
        "strength": strength,
        "props": props,
        "fact_ids": list(fact_ids),
        "provider": provider,
        "org_id": org_id,
        "as_of": as_of,
        "created_by": actor,
        "updated_by": actor,
    }
    stmt: Any = pg_insert(GraphEdge).values(**values)
    stmt = stmt.on_conflict_do_update(
        index_elements=["edge_key"],
        index_where=text("is_deleted = 0"),
        set_={
            "src_entity_id": stmt.excluded.src_entity_id,
            "dst_entity_id": stmt.excluded.dst_entity_id,
            "rel_type": stmt.excluded.rel_type,
            "strength": stmt.excluded.strength,
            "props": stmt.excluded.props,
            # An edge backed by facts from several documents keeps every source fact; a plain
            # `fact_ids = excluded.fact_ids` would drop the earlier document's evidence.
            "fact_ids": text("ARRAY(SELECT DISTINCT unnest(graph_edges.fact_ids || EXCLUDED.fact_ids))"),
            "provider": stmt.excluded.provider,
            "org_id": stmt.excluded.org_id,
            "as_of": stmt.excluded.as_of,
            "updated_by": stmt.excluded.updated_by,
        },
    ).returning(*GraphEdge.__table__.c)
    row = session.execute(stmt).one()
    obj = session.get(GraphEdge, row.id, populate_existing=True)
    if obj is None:  # pragma: no cover - RETURNING just produced it
        raise LookupError("graph_edges row disappeared after upsert")
    return obj


def project_linked_edges(
    session: Session,
    *,
    org_id: uuid.UUID | None,
    fact_ids: Sequence[uuid.UUID],
) -> list[GraphEdge]:
    """Edges in one visibility scope whose fact_ids overlap the project's (possibly deleted) facts."""
    stmt = select(GraphEdge).where(GraphEdge.is_deleted == 0)
    if org_id is None:
        stmt = stmt.where(GraphEdge.org_id.is_(None))
    else:
        stmt = stmt.where(GraphEdge.org_id == org_id)
    if not fact_ids:
        return []
    stmt = stmt.where(GraphEdge.fact_ids.overlap(list(fact_ids)))
    return list(session.scalars(stmt).all())
