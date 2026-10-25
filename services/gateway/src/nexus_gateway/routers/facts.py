"""GET /projects/{id}/facts. Contract: contracts/openapi.yaml (tags: facts)."""

from __future__ import annotations

import uuid
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, or_, select

from nexus_common.auth import Principal
from nexus_common.db import session_scope
from nexus_common.models import Document, Entity, ExtractionRun, Fact, ProjectDocument
from nexus_contracts.generated.api import (
    EntityKind,
    EntityRef,
    FactKind,
    FactPage,
    Quote,
    VerifyStatus,
)
from nexus_contracts.generated.api import (
    Fact as FactOut,
)
from nexus_gateway.deps import (
    RateLimitState,
    RequestIdJSONResponse,
    gateway_principal,
    load_project,
    rate_limited,
    rate_limited_response,
    validate_request_id,
)

router = APIRouter(tags=["facts"], dependencies=[Depends(validate_request_id)])

_FactKind = Literal[
    "shareholder",
    "officer",
    "subsidiary",
    "disclosed_related_party",
    "top_customer",
    "top_supplier",
    "related_transaction",
    "concert_party",
    "voting_proxy",
    "trust_or_platform",
    "cornerstone_investor",
    "inquiry_verification",
    "alias",
    "contract_term",
    "visit_record",
]
_VerifyStatus = Literal["verified", "verified_fuzzy", "unverified"]
_EntityKind = Literal["company", "person", "trust", "fund"]


def _entity_ref(entity: Entity | None) -> EntityRef | None:
    if entity is None:
        return None
    return EntityRef(
        id=entity.id,
        kind=EntityKind(root=cast(_EntityKind, entity.kind)),
        name=entity.name,
        uscc=entity.uscc,
    )


def _fact_out(
    fact: Fact,
    document: Document,
    run: ExtractionRun,
    entities: dict[uuid.UUID, Entity],
) -> FactOut:
    subject = entities.get(fact.subject_entity_id) if fact.subject_entity_id else None
    obj = entities.get(fact.object_entity_id) if fact.object_entity_id else None
    return FactOut(
        id=fact.id,
        kind=FactKind(root=cast(_FactKind, fact.kind)),
        subject=_entity_ref(subject),
        object=_entity_ref(obj),
        payload=fact.payload,
        quote=Quote(
            document_id=fact.document_id,
            document_title=document.title,
            page_start=fact.page_start,
            page_end=fact.page_end,
            text=fact.quote,
            bboxes=None,
        ),
        verify_status=VerifyStatus(root=cast(_VerifyStatus, fact.verify_status)),
        similarity=str(fact.similarity) if fact.similarity is not None else None,
        conflict=bool(fact.conflict),
        model=run.model,
        prompt_version=run.prompt_version,
        created_at=fact.created_at,
    )


@router.get(
    "/projects/{project_id}/facts",
    response_model=FactPage,
    response_class=RequestIdJSONResponse,
    operation_id="listFacts",
)
def list_facts(
    project_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
    limit: Annotated[RateLimitState, Depends(rate_limited(enforce=False))],
    kind: Annotated[_FactKind | None, Query()] = None,
    verify_status: Annotated[_VerifyStatus | None, Query()] = None,
    document_id: Annotated[uuid.UUID | None, Query()] = None,
    entity_id: Annotated[uuid.UUID | None, Query()] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> FactPage | RequestIdJSONResponse:
    if limit.retry_after is not None:
        return rate_limited_response(limit.retry_after)
    project = load_project(project_id, current, "read")
    # document_id / entity_id are filters, not sub-resources: the query below is already limited to the
    # project's documents, so an id from another project simply matches nothing (tasks.yaml T22 AC2).
    with session_scope(project.org_id) as session:
        project_documents = select(ProjectDocument.document_id).where(
            ProjectDocument.project_id == project.id,
            ProjectDocument.is_deleted == 0,
        )
        filters: list[Any] = [
            Fact.document_id.in_(project_documents),
            Fact.is_deleted == 0,
        ]
        if kind is not None:
            filters.append(Fact.kind == kind)
        if verify_status is not None:
            filters.append(Fact.verify_status == verify_status)
        if document_id is not None:
            filters.append(Fact.document_id == document_id)
        if entity_id is not None:
            filters.append(or_(Fact.subject_entity_id == entity_id, Fact.object_entity_id == entity_id))

        total = int(
            session.execute(
                select(func.count())
                .select_from(Fact)
                .join(Document, Document.id == Fact.document_id)
                .where(*filters, Document.is_deleted == 0)
            ).scalar_one()
        )
        rows = session.execute(
            select(Fact, Document, ExtractionRun)
            .join(Document, Document.id == Fact.document_id)
            .join(ExtractionRun, ExtractionRun.id == Fact.extraction_run_id)
            .where(*filters, Document.is_deleted == 0)
            .order_by(Fact.document_id, Fact.page_start, Fact.id)
            .offset((page - 1) * size)
            .limit(size)
        ).all()

        linked_entity_ids = {
            linked_id
            for fact, _, _ in rows
            for linked_id in (fact.subject_entity_id, fact.object_entity_id)
            if linked_id is not None
        }
        entities: dict[uuid.UUID, Entity] = {}
        if linked_entity_ids:
            entities = {
                entity.id: entity
                for entity in session.execute(
                    select(Entity).where(
                        Entity.id.in_(linked_entity_ids),
                        Entity.is_deleted == 0,
                    )
                )
                .scalars()
                .all()
            }

        items = [_fact_out(fact, document, run, entities) for fact, document, run in rows]
        return FactPage(items=items, page=page, size=size, total=total)


__all__ = ["router"]
