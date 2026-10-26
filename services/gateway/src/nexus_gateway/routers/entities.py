"""Entity search and cross-issuer traversal (contracts/openapi.yaml tags: graph).

Read-only: the graph service owns the traversal, the gateway forwards the caller's Principal and trims the
response to the contract's page shape.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from nexus_common.auth import Principal
from nexus_contracts.generated.api import EntityPage, EntityRef, IssuerPath
from nexus_gateway.deps import RequestIdJSONResponse, gateway_principal, validate_request_id
from nexus_gateway.middleware import call_internal, rate_limit

router = APIRouter(
    tags=["graph"],
    dependencies=[Depends(validate_request_id), Depends(rate_limit())],
)


@router.get(
    "/entities/search",
    response_model=EntityPage,
    response_class=RequestIdJSONResponse,
    operation_id="searchEntities",
)
def search_entities(
    current: Annotated[Principal, Depends(gateway_principal)],
    q: Annotated[str, Query(min_length=1, max_length=200)],
    kind: Annotated[str | None, Query(min_length=1, max_length=20)] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> EntityPage:
    params: dict[str, object] = {"q": q, "limit": max(1, page * size)}
    if kind is not None:
        params["kind"] = kind
    payload = call_internal(
        current,
        "graph",
        "GET",
        "/internal/graph/entities/search",
        params=params,
    )
    items = [EntityRef.model_validate(item) for item in payload or []]
    offset = (page - 1) * size
    return EntityPage(items=items[offset : offset + size], page=page, size=size, total=len(items))


@router.get(
    "/entities/{entity_id}/issuers",
    response_model=list[IssuerPath],
    response_class=RequestIdJSONResponse,
    operation_id="crossIssuerLookup",
)
def cross_issuer_lookup(
    entity_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
    max_hops: Annotated[int, Query(ge=1, le=5)] = 3,
    include_weak: Annotated[bool, Query()] = False,
) -> list[IssuerPath]:
    payload = call_internal(
        current,
        "graph",
        "POST",
        "/internal/graph/cross-issuers",
        payload={
            "entity_id": str(entity_id),
            "max_hops": max_hops,
            "include_weak": include_weak,
        },
    )
    issuers = payload.get("issuers", []) if isinstance(payload, dict) else []
    return [IssuerPath.model_validate(item) for item in issuers]


__all__ = ["router"]
