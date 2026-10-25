"""Database access for the graph service (PG snapshot + project/fact lookup)."""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from datetime import date
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from nexus_common.db import Repository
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

    The graph itself is org-wide; a project's subgraph is the set of entities referenced by the
    project's own verified facts plus the issuer (plan.md T18: entity/edge must belong to the
    project subgraph).
    """
    ids: set[uuid.UUID] = set()
    if project.issuer_entity_id is not None:
        ids.add(project.issuer_entity_id)
    for fact in facts if facts is not None else active_project_facts(session, project.id):
        if fact.subject_entity_id is not None:
            ids.add(fact.subject_entity_id)
        if fact.object_entity_id is not None:
            ids.add(fact.object_entity_id)
    return ids


def registry_facts_for_entities(session: Session, entity_ids: Iterable[uuid.UUID]) -> list[RegistryFact]:
    ids = list(dict.fromkeys(entity_ids))
    if not ids:
        return []
    return list(
        session.scalars(
            select(RegistryFact).where(
                RegistryFact.entity_id.in_(ids),
                RegistryFact.is_deleted == 0,
            )
        ).all()
    )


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
    }
    return GraphEdgeRepo(session).upsert(
        ["edge_key"],
        values,
        index_where="is_deleted = 0",
        update_fields=[
            "src_entity_id",
            "dst_entity_id",
            "rel_type",
            "strength",
            "props",
            "fact_ids",
            "provider",
            "org_id",
            "as_of",
        ],
    )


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
