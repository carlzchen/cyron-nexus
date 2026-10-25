"""Select the candidate entities that US-05 allows us to enrich (top-5 customers/suppliers, ≥5% holders)."""

from __future__ import annotations

import uuid
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from nexus_common.models import Fact, ProjectDocument
from nexus_registry.service.types import VERIFIED_STATUSES, EntityView

SHAREHOLDER_THRESHOLD = Decimal("0.05")
TOP_N = 5


def candidate_entity_ids(session: Session, *, project_id: uuid.UUID, issuer: EntityView) -> list[uuid.UUID]:
    """Entities worth a registry lookup for this project, in deterministic order.

    Only facts attached to the project's own documents count; unverified facts are ignored because
    they do not participate in rules (spec 11.2).
    """
    document_ids = list(
        session.scalars(
            select(ProjectDocument.document_id).where(
                ProjectDocument.project_id == project_id,
                ProjectDocument.is_deleted == 0,
            )
        ).all()
    )
    if not document_ids:
        return []

    facts = session.scalars(
        select(Fact).where(
            Fact.document_id.in_(document_ids),
            Fact.is_deleted == 0,
            Fact.verify_status.in_(VERIFIED_STATUSES),
        )
    ).all()

    candidates: dict[uuid.UUID, None] = {}
    for fact in facts:
        target = _candidate_for(fact, issuer)
        if target is not None and target != issuer.id:
            candidates[target] = None
    return sorted(candidates, key=str)


def _candidate_for(fact: Fact, issuer: EntityView) -> uuid.UUID | None:
    payload: dict[str, Any] = dict(fact.payload or {})
    if fact.kind in ("top_customer", "top_supplier"):
        if not _in_top_five(payload):
            return None
        return fact.subject_entity_id
    if fact.kind == "shareholder":
        if not _holds_issuer(fact, payload, issuer):
            return None
        ratio = _ratio(payload.get("ratio"))
        if ratio is None or ratio < SHAREHOLDER_THRESHOLD:
            return None
        return fact.subject_entity_id
    return None


def _in_top_five(payload: dict[str, Any]) -> bool:
    rank = payload.get("rank")
    if rank is None:
        # The document says "前五大" but the extractor may omit the rank; keep it as a candidate.
        return True
    try:
        return int(rank) <= TOP_N
    except (TypeError, ValueError):
        return False


def _holds_issuer(fact: Fact, payload: dict[str, Any], issuer: EntityView) -> bool:
    linked = fact.object_entity_id == issuer.id
    named = fact.object_entity_id is None and payload.get("company_name") == issuer.name
    return bool(linked or named)


def _ratio(raw: Any) -> Decimal | None:
    value = raw.get("value") if isinstance(raw, dict) else raw
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
