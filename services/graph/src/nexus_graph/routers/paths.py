"""/internal/graph/paths, /internal/graph/neighbors. Contract: contracts/internal.yaml."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends

from nexus_common.auth import Principal, internal_principal
from nexus_contracts.generated.internal import (
    NeighborQuery,
    NeighborResult,
    PathQuery,
    PathQueryResult,
)
from nexus_graph.service import queries

router = APIRouter(tags=["graph"])


@router.post("/internal/graph/paths", response_model=PathQueryResult)
def find_paths(
    query: PathQuery,
    principal: Annotated[Principal, Depends(internal_principal)],
) -> PathQueryResult:
    return queries.find_paths(org_id=principal.org_id, query=query)


@router.post("/internal/graph/neighbors", response_model=NeighborResult)
def get_neighbors(
    query: NeighborQuery,
    principal: Annotated[Principal, Depends(internal_principal)],
) -> NeighborResult:
    return queries.neighbors(org_id=principal.org_id, query=query)
