"""Repository helpers for entity resolution: load facts/entities and persist the resolution result."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Sequence
from decimal import Decimal

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from nexus_common.db import Repository
from nexus_common.documents import superseded_in_project
from nexus_common.models import Entity, EntityAlias, EntityCandidate, Fact, Project, ProjectDocument
from nexus_extract_worker.service.resolution import (
    AliasRef,
    EntityRef,
    ExistingEntity,
)
from nexus_extract_worker.service.resolution import (
    EntityCandidate as ResolvedCandidate,
)


class _EntityRepo(Repository[Entity]):
    model = Entity


class _AliasRepo(Repository[EntityAlias]):
    model = EntityAlias


class _CandidateRepo(Repository[EntityCandidate]):
    model = EntityCandidate


def load_project_facts(session: Session, project_id: uuid.UUID) -> list[Fact]:
    """All live facts of the documents attached to a project (public + current org).

    Facts of superseded prospectus versions are left out (X17): only the latest version describes the issuer.
    """
    stale = superseded_in_project(session, project_id)
    stmt = (
        select(Fact)
        .join(ProjectDocument, ProjectDocument.document_id == Fact.document_id)
        .where(
            ProjectDocument.project_id == project_id,
            ProjectDocument.is_deleted == 0,
            Fact.is_deleted == 0,
        )
        .order_by(Fact.id)
    )
    if stale:
        stmt = stmt.where(Fact.document_id.not_in(stale))
    return list(session.execute(stmt).scalars().all())


def load_existing_entities(session: Session) -> list[ExistingEntity]:
    """Entities visible to the current session (public + current org)."""
    rows = session.execute(select(Entity).where(Entity.is_deleted == 0).order_by(Entity.id)).scalars()
    return [
        ExistingEntity(
            id=str(row.id),
            kind=row.kind,  # type: ignore[arg-type]
            name=row.name,
            uscc=row.uscc,
            hk_cr_no=row.hk_cr_no,
            lei=row.lei,
            person_scope_key=row.person_scope_key,
        )
        for row in rows
    ]


def load_alias_map(session: Session) -> dict[str, str]:
    """`alias -> canonical entity name` from entity_aliases (definition tables from earlier runs)."""
    stmt = (
        select(EntityAlias.alias, Entity.name)
        .join(Entity, Entity.id == EntityAlias.entity_id)
        .where(EntityAlias.is_deleted == 0, Entity.is_deleted == 0)
        .order_by(EntityAlias.created_at)
    )
    return {str(alias): str(name) for alias, name in session.execute(stmt).all()}


def ensure_entity(session: Session, ref: EntityRef, *, org_id: uuid.UUID | None) -> tuple[uuid.UUID, bool]:
    """Return (entity id, created). Reuse an existing entity when the resolution rules allow it."""
    if ref.entity_id is not None:
        return uuid.UUID(str(ref.entity_id)), False

    existing = _find_existing(session, ref, org_id=org_id)
    if existing is not None:
        return existing.id, False

    row = _EntityRepo(session).add(
        org_id=org_id,
        kind=ref.kind,
        name=ref.name,
        uscc=ref.uscc,
        hk_cr_no=ref.hk_cr_no,
        lei=ref.lei,
        person_scope_key=ref.person_scope_key if ref.kind == "person" else None,
        attrs={},
    )
    return row.id, True


def _find_existing(session: Session, ref: EntityRef, *, org_id: uuid.UUID | None) -> Entity | None:
    if ref.kind == "company":
        for column, value in (
            (Entity.uscc, ref.uscc),
            (Entity.hk_cr_no, ref.hk_cr_no),
            (Entity.lei, ref.lei),
        ):
            if not value:
                continue
            stmt = (
                select(Entity)
                .where(
                    Entity.is_deleted == 0,
                    Entity.kind == "company",
                    column == value,
                )
                .order_by(Entity.org_id.is_(None).desc())
                .limit(1)
            )
            hit = session.execute(stmt).scalars().first()
            if hit is not None:
                return hit
    elif ref.kind == "person":
        stmt = (
            select(Entity)
            .where(
                Entity.is_deleted == 0,
                Entity.kind == "person",
                Entity.name == ref.name,
                Entity.person_scope_key == ref.person_scope_key,
            )
            .order_by(Entity.org_id.is_(None).desc())
            .limit(1)
        )
        hit = session.execute(stmt).scalars().first()
        if hit is not None:
            return hit

    # No identifier: only match inside the exact same visibility domain (never merge public with private).
    stmt = select(Entity).where(
        Entity.is_deleted == 0,
        Entity.kind == ref.kind,
        Entity.name == ref.name,
    )
    stmt = stmt.where(Entity.org_id.is_(None)) if org_id is None else stmt.where(Entity.org_id == org_id)
    return session.execute(stmt.limit(1)).scalars().first()


def ensure_alias(
    session: Session,
    *,
    entity_id: uuid.UUID,
    alias: AliasRef,
    org_id: uuid.UUID | None,
    source_fact_id: uuid.UUID | None,
) -> bool:
    existing = session.execute(
        select(EntityAlias.id).where(
            EntityAlias.entity_id == entity_id,
            EntityAlias.alias == alias.alias,
            EntityAlias.is_deleted == 0,
        )
    ).first()
    if existing is not None:
        return False
    _AliasRepo(session).add(
        org_id=org_id,
        entity_id=entity_id,
        alias=alias.alias,
        alias_type="short",
        source_fact_id=source_fact_id,
    )
    return True


def ensure_candidate(
    session: Session,
    *,
    candidate: ResolvedCandidate,
    entity_a_id: uuid.UUID,
    entity_b_id: uuid.UUID,
    org_id: uuid.UUID | None,
    fact_ids: dict[int, uuid.UUID],
) -> bool:
    a_id, b_id = (entity_a_id, entity_b_id) if entity_a_id < entity_b_id else (entity_b_id, entity_a_id)
    existing = session.execute(
        select(EntityCandidate.id).where(
            EntityCandidate.entity_a_id == a_id,
            EntityCandidate.entity_b_id == b_id,
            EntityCandidate.kind == candidate.kind,
            EntityCandidate.is_deleted == 0,
        )
    ).first()
    if existing is not None:
        return False

    evidence = [
        {
            "reason": item.reason,
            "fact_id": str(fact_ids[item.fact_index])
            if item.fact_index is not None and item.fact_index in fact_ids
            else None,
            "detail": item.detail,
        }
        for item in candidate.evidence
    ]
    _CandidateRepo(session).add(
        org_id=org_id,
        entity_a_id=a_id,
        entity_b_id=b_id,
        kind=candidate.kind,
        confidence=Decimal(str(candidate.confidence)),
        evidence=evidence,
    )
    return True


def backfill_fact_entities(
    session: Session,
    *,
    fact_id: uuid.UUID,
    subject_entity_id: uuid.UUID | None,
    object_entity_id: uuid.UUID | None,
) -> None:
    values: dict[str, uuid.UUID] = {}
    if subject_entity_id is not None:
        values["subject_entity_id"] = subject_entity_id
    if object_entity_id is not None:
        values["object_entity_id"] = object_entity_id
    if not values:
        return
    session.execute(update(Fact).where(Fact.id == fact_id).values(**values))


def find_company_by_name(session: Session, name: str) -> Entity | None:
    stmt = (
        select(Entity)
        .where(Entity.is_deleted == 0, Entity.kind == "company", Entity.name == name)
        .order_by(Entity.org_id.is_(None).desc())
        .limit(1)
    )
    return session.execute(stmt).scalars().first()


def create_public_company(session: Session, name: str) -> Entity:
    return _EntityRepo(session).add(kind="company", name=name, org_id=None, attrs={})


def set_project_issuer(session: Session, *, project_id: uuid.UUID, entity_id: uuid.UUID) -> None:
    session.execute(update(Project).where(Project.id == project_id).values(issuer_entity_id=entity_id))


def facts_digest(facts: Sequence[Fact]) -> str:
    """Fingerprint resolution inputs without including fields written by resolution itself."""
    inputs = [
        {"id": str(fact.id), "document_id": str(fact.document_id), "kind": fact.kind, "payload": fact.payload}
        for fact in sorted(facts, key=lambda item: str(item.id))
    ]
    material = json.dumps(inputs, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]
