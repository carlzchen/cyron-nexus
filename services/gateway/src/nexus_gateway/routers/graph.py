"""graph, graph/edges/{edge_key}, entities/{id}/issuers. Contract: contracts/openapi.yaml."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query

from nexus_common.auth import Principal
from nexus_common.errors import NexusError
from nexus_contracts.generated.api import EdgeEvidence, IssuerPath, Subgraph
from nexus_gateway.clients import Internal
from nexus_gateway.deps import (
    RateLimitState,
    RequestIdJSONResponse,
    gateway_principal,
    load_in_project,
    load_project,
    rate_limited,
    rate_limited_response,
    validate_request_id,
)

router = APIRouter(
    tags=["graph"],
    dependencies=[Depends(validate_request_id), Depends(rate_limited())],
)


@router.get(
    "/projects/{project_id}/graph",
    response_model=Subgraph,
    response_class=RequestIdJSONResponse,
    operation_id="getProjectGraph",
)
def get_project_graph(
    project_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
    limit: Annotated[RateLimitState, Depends(rate_limited(enforce=False))],
    depth: Annotated[int, Query(ge=1, le=5)] = 3,
    include_weak: Annotated[bool, Query()] = True,
) -> Subgraph | RequestIdJSONResponse:
    if limit.retry_after is not None:
        return rate_limited_response(limit.retry_after)
    project = load_project(project_id, current, "read")
    with Internal(current) as clients:
        return clients.graph.project_subgraph(project.id, depth=depth, include_weak=include_weak)


@router.get(
    "/projects/{project_id}/graph/edges/{edge_key}",
    response_model=EdgeEvidence,
    response_class=RequestIdJSONResponse,
    operation_id="getEdgeEvidence",
)
def get_edge_evidence(
    project_id: uuid.UUID,
    edge_key: Annotated[str, Path(pattern=r"^[0-9a-f]{64}$")],
    current: Annotated[Principal, Depends(gateway_principal)],
    limit: Annotated[RateLimitState, Depends(rate_limited(enforce=False))],
) -> EdgeEvidence | RequestIdJSONResponse:
    if limit.retry_after is not None:
        return rate_limited_response(limit.retry_after)
    project = load_project(project_id, current, "read")
    edge = load_in_project(project, "edge", edge_key)
    with Internal(current) as clients:
        return clients.graph.get_edge(project.id, edge.edge_key)


@router.get(
    "/entities/{entity_id}/issuers",
    response_model=list[IssuerPath],
    response_class=RequestIdJSONResponse,
    operation_id="crossIssuerLookup",
)
def cross_issuer_lookup(
    entity_id: uuid.UUID,
    current: Annotated[Principal, Depends(gateway_principal)],
    limit: Annotated[RateLimitState, Depends(rate_limited(enforce=False))],
    max_hops: Annotated[int, Query(ge=1, le=5)] = 3,
) -> list[IssuerPath] | RequestIdJSONResponse:
    if limit.retry_after is not None:
        return rate_limited_response(limit.retry_after)
    raise NexusError("NOT_IMPLEMENTED", "cross-issuer lookup is implemented in M2")


__all__ = ["router"]
