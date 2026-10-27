"""Safely materialise scoped KYB shareholders from validated registry facts."""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from nexus_common.context import actor_var
from nexus_common.db import session_scope
from nexus_common.models import Entity, Project, RegistryFact

USCC = re.compile(r"^[0-9A-HJ-NPQRTUWXY]{2}[0-9]{6}[0-9A-HJ-NPQRTUWXY]{10}$")


def shareholder_identity(holder: dict[str, Any]) -> tuple[str, str, str | None] | None:
    name = str(holder.get("holder_name") or "").strip()
    if not name or len(name) > 300:
        return None
    kind = holder.get("holder_type")
    if kind == "natural_person":
        return "person", name, None
    uscc = str(holder.get("holder_uscc") or "").strip()
    if kind == "company" and USCC.fullmatch(uscc):
        return "company", name, uscc
    # Do not infer an identity or merge companies by name alone.
    return None


def resolve_shareholder(
    session: Session, project: Project, registry: RegistryFact, holder: dict[str, Any]
) -> Entity | None:
    identity = shareholder_identity(holder)
    if identity is None:
        return None
    kind, name, uscc = identity
    stmt = select(Entity).where(Entity.is_deleted == 0, Entity.kind == kind)
    stmt = (
        stmt.where(Entity.org_id.is_(None))
        if registry.org_id is None
        else stmt.where(Entity.org_id == registry.org_id)
    )
    if kind == "person":
        stmt = stmt.where(Entity.name == name, Entity.person_scope_key == project.issuer_key)
    else:
        stmt = stmt.where(Entity.uscc == uscc)
    return session.scalars(stmt.limit(1)).first()


def materialize_shareholders(project: Project, registry_facts: Sequence[RegistryFact]) -> None:
    """Only verified public facts create public entities; private facts remain in their org."""
    groups: dict[uuid.UUID | None, list[dict[str, Any]]] = {}
    for fact in registry_facts:
        if fact.fact_kind != "shareholder" or fact.org_id not in (None, project.org_id):
            continue
        for holder in (fact.payload or {}).get("holders", []):
            if isinstance(holder, dict) and shareholder_identity(holder) is not None:
                groups.setdefault(fact.org_id, []).append(holder)
    for scope, holders in groups.items():
        with session_scope(scope) as session:
            for holder in holders:
                identity = shareholder_identity(holder)
                assert identity is not None
                kind, name, uscc = identity
                # A conflict means the same identifier already exists in this visibility domain.
                session.execute(
                    pg_insert(Entity)
                    .values(
                        org_id=scope,
                        kind=kind,
                        name=name,
                        uscc=uscc,
                        person_scope_key=project.issuer_key if kind == "person" else None,
                        attrs={},
                        created_by=actor_var.get(),
                        updated_by=actor_var.get(),
                    )
                    .on_conflict_do_nothing()
                )
