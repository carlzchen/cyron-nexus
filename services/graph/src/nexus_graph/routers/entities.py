"""/internal/graph/entities/search, cross-issuers and project UBO. Contract: contracts/internal.yaml."""

from __future__ import annotations

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path, Query

from nexus_common.auth import Principal, internal_principal
from nexus_contracts.generated.internal import (
    CrossIssuerQuery,
    CrossIssuerResult,
    EntityRef,
    UboGraphResult,
    UboQuery,
)
from nexus_graph.service import cross_issuer, entity_search, ubo_graph

router = APIRouter(tags=["graph"])

_EntityKind = Literal["company", "person", "trust", "fund"]


@router.get("/internal/graph/entities/search", response_model=list[EntityRef])
def search_entities(
    q: Annotated[str, Query(min_length=1, max_length=200)],
    principal: Annotated[Principal, Depends(internal_principal)],
    kind: Annotated[_EntityKind | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> list[EntityRef]:
    return entity_search.search_entities(org_id=principal.org_id, q=q, kind=kind, limit=limit)


@router.post("/internal/graph/cross-issuers", response_model=CrossIssuerResult)
def cross_issuers(
    query: CrossIssuerQuery,
    principal: Annotated[Principal, Depends(internal_principal)],
) -> CrossIssuerResult:
    return cross_issuer.find_issuers(query, org_id=principal.org_id)


@router.post("/internal/graph/projects/{project_id}/ubo", response_model=UboGraphResult)
def compute_ubo(
    project_id: Annotated[uuid.UUID, Path()],
    query: UboQuery,
    principal: Annotated[Principal, Depends(internal_principal)],
) -> UboGraphResult:
    return ubo_graph.compute_ubo(query, org_id=principal.org_id, project_id=project_id)
