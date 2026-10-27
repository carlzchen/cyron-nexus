"""Bounded KYB shareholder discovery from independently verified public companies.

The only user-supplied value sent to public search is the project USCC. Names and
private facts are never forwarded or promoted into the public entity domain.
"""

from __future__ import annotations

import re
import uuid
from collections import Counter, deque
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from nexus_common import degrade
from nexus_common.db import session_scope
from nexus_common.errors import NexusError, TransientError
from nexus_common.models import (
    Document,
    Entity,
    EntityCandidate,
    Fact,
    GraphEdge,
    Project,
    ProjectDocument,
    RegistryFact,
    UboResult,
)
from nexus_registry.providers.qcc import QccProvider
from nexus_registry.providers.tianyancha import TianyanchaProvider
from nexus_registry.service.lookup import lookup

USCC = re.compile(r"^[0-9A-HJ-NPQRTUWXY]{2}[0-9]{6}[0-9A-HJ-NPQRTUWXY]{10}$")
MAX_DEPTH = 10
MAX_COMPANIES = 50


def _public_entity(uscc: str, name: str, actor: str) -> uuid.UUID:
    """Insert a public identity only from a verified public response; races are safe."""
    with session_scope(None) as session:
        entity_id = session.execute(
            select(Entity.id).where(
                Entity.org_id.is_(None), Entity.kind == "company", Entity.uscc == uscc, Entity.is_deleted == 0
            )
        ).scalar_one_or_none()
        if entity_id is not None:
            return entity_id
        entity_id = session.execute(
            pg_insert(Entity)
            .values(
                org_id=None,
                kind="company",
                name=name,
                uscc=uscc,
                attrs={},
                created_by=actor,
                updated_by=actor,
            )
            .on_conflict_do_nothing()
            .returning(Entity.id)
        ).scalar_one_or_none()
        if entity_id is not None:
            return entity_id
        return session.execute(
            select(Entity.id).where(
                Entity.org_id.is_(None), Entity.kind == "company", Entity.uscc == uscc, Entity.is_deleted == 0
            )
        ).scalar_one()


def _verified_public_root(
    uscc: str, org_id: uuid.UUID, actor: str, skipped: Counter[str]
) -> uuid.UUID | None:
    for provider in (TianyanchaProvider(org_id=org_id), QccProvider(org_id=org_id)):
        try:
            result = provider.search(uscc, query_type="uscc", limit=10, org_id=org_id)
        except TransientError:
            skipped[f"{provider.name}:error"] += 1
            continue
        for item in result.skipped:
            skipped[f"{item.provider}:{item.reason}"] += 1
        names = {
            str(item.name).strip()
            for item in result
            if (item.uscc or "").strip().upper() == uscc and str(item.name).strip()
        }
        if len(names) == 1:
            name = names.pop()
            if len(name) <= 300:
                entity_id = _public_entity(uscc, name, actor)
                with session_scope(None) as session:
                    entity = session.get(Entity, entity_id)
                    if entity is None or entity.name.strip() != name:
                        skipped[f"{provider.name}:identity_conflict"] += 1
                        return None
                return entity_id
        if len(names) > 1:
            skipped[f"{provider.name}:ambiguous"] += 1
            return None
    return None


def _attach_verified_root(
    org_id: uuid.UUID, project_id: uuid.UUID, original_id: uuid.UUID, public_id: uuid.UUID, uscc: str
) -> bool:
    """Switch only an unreferenced placeholder. Never rewrite or discard private evidence."""
    with session_scope(org_id) as session:
        project = session.execute(
            select(Project).where(Project.id == project_id, Project.is_deleted == 0).with_for_update()
        ).scalar_one_or_none()
        if (
            project is None
            or project.scenario != "kyb"
            or project.issuer_key != f"kyb:{uscc}"
            or project.issuer_entity_id != original_id
        ):
            return False
        if original_id == public_id:
            return True
        references = (
            select(Fact.id)
            .where(
                Fact.is_deleted == 0,
                or_(Fact.subject_entity_id == original_id, Fact.object_entity_id == original_id),
            )
            .limit(1),
            select(GraphEdge.id)
            .where(
                GraphEdge.is_deleted == 0,
                or_(GraphEdge.src_entity_id == original_id, GraphEdge.dst_entity_id == original_id),
            )
            .limit(1),
            select(EntityCandidate.id)
            .where(
                EntityCandidate.is_deleted == 0,
                or_(EntityCandidate.entity_a_id == original_id, EntityCandidate.entity_b_id == original_id),
            )
            .limit(1),
            select(RegistryFact.id)
            .where(RegistryFact.is_deleted == 0, RegistryFact.entity_id == original_id)
            .limit(1),
            select(UboResult.id)
            .where(UboResult.is_deleted == 0, UboResult.entity_id == original_id)
            .limit(1),
            select(ProjectDocument.id)
            .join(Document, Document.id == ProjectDocument.document_id)
            .where(
                ProjectDocument.project_id == project_id,
                ProjectDocument.is_deleted == 0,
                Document.is_deleted == 0,
            )
            .limit(1),
        )
        if any(session.execute(stmt).first() is not None for stmt in references):
            return False
        project.issuer_entity_id = public_id
        project.completeness = "incomplete"
        session.flush()
    return True


def _ratio(holder: dict[str, Any]) -> Decimal | None:
    raw = holder.get("ratio")
    if isinstance(raw, dict):
        raw = raw.get("value")
    try:
        value = Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return value if value.is_finite() and Decimal(0) <= value <= Decimal(1) else None


def enrich_kyb(*, org_id: uuid.UUID, actor: str, project_id: uuid.UUID) -> dict[str, Any]:
    with session_scope(org_id) as session:
        project = session.get(Project, project_id)
        if project is None or project.is_deleted != 0 or project.scenario != "kyb":
            raise NexusError("PROJECT_NOT_FOUND", "KYB project not found")
        original_id = project.issuer_entity_id
        uscc = project.issuer_key.removeprefix("kyb:") if project.issuer_key.startswith("kyb:") else ""
    if original_id is None or not USCC.fullmatch(uscc):
        raise NexusError("VALIDATION_ERROR", "KYB subject identifier is missing or invalid")
    skipped: Counter[str] = Counter()
    root = _verified_public_root(uscc, org_id, actor, skipped)
    if root is None or not _attach_verified_root(org_id, project_id, original_id, root, uscc):
        return {
            "candidates": 0,
            "looked_up": 0,
            "facts_written": 0,
            "skipped": dict(skipped),
            "degraded_level": degrade.noted_level(),
            "kyb_incomplete": True,
            "kyb_reason": "public subject not verified or private evidence requires review",
        }

    queue: deque[tuple[uuid.UUID, int]] = deque([(root, 0)])
    seen: set[uuid.UUID] = set()
    scheduled_codes: set[str] = {uscc}
    written = 0
    incomplete = False
    while queue and len(seen) < MAX_COMPANIES:
        entity_id, depth = queue.popleft()
        if entity_id in seen:
            continue
        seen.add(entity_id)
        result = lookup(
            entity_id=entity_id,
            fact_kinds=["basic", "shareholder", "officer"],
            org_id=org_id,
            actor=actor,
            project_id=project_id,
        )
        written += sum(not item.from_cache for item in result.results)
        for item in result.skipped:
            skipped[f"{item.provider.root}:{item.reason}"] += 1
        shareholder = [item for item in result.results if item.fact_kind.root == "shareholder"]
        if len(shareholder) != 1:
            incomplete = True
            continue
        fact = shareholder[0]
        holders = fact.payload.get("holders", [])
        if fact.provider.root in {"akshare", "fixture"} or not isinstance(holders, list) or not holders:
            incomplete = True
            continue
        total = Decimal(0)
        for holder in holders:
            if not isinstance(holder, dict):
                incomplete = True
                continue
            ratio = _ratio(holder)
            if ratio is None:
                incomplete = True
            else:
                total += ratio
            kind = holder.get("holder_type")
            if kind == "natural_person":
                if not str(holder.get("holder_name") or "").strip():
                    incomplete = True
                continue
            child_uscc = str(holder.get("holder_uscc") or "").strip().upper()
            name = str(holder.get("holder_name") or "").strip()
            if kind != "company" or not USCC.fullmatch(child_uscc) or not name or len(name) > 300:
                incomplete = True
                continue
            if child_uscc not in scheduled_codes and len(scheduled_codes) >= MAX_COMPANIES:
                incomplete = True
                continue
            scheduled_codes.add(child_uscc)
            child_id = _public_entity(child_uscc, name, actor)
            if child_id not in seen:
                if depth + 1 >= MAX_DEPTH:
                    incomplete = True
                else:
                    queue.append((child_id, depth + 1))
        if total < Decimal("0.999") or total > Decimal("1.001"):
            incomplete = True
    if queue:
        incomplete = True
    return {
        "candidates": len(seen),
        "looked_up": len(seen),
        "facts_written": written,
        "skipped": dict(skipped),
        "degraded_level": degrade.noted_level(),
        "kyb_incomplete": incomplete,
        "kyb_reason": "shareholder data incomplete" if incomplete else None,
    }
