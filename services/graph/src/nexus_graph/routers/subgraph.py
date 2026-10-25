"""/internal/graph/projects/{id}/subgraph. Contract: contracts/internal.yaml."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from nexus_common.auth import Principal, internal_principal
from nexus_contracts.generated.internal import Subgraph
from nexus_graph.service import queries

router = APIRouter(tags=["graph"])


@router.get(
    "/internal/graph/projects/{project_id}/subgraph",
    response_model=Subgraph,
)
def get_subgraph(
    project_id: uuid.UUID,
    principal: Annotated[Principal, Depends(internal_principal)],
    depth: Annotated[int, Query(ge=1, le=5)] = 3,
    include_weak: Annotated[bool, Query()] = True,
) -> Subgraph:
    return queries.subgraph(
        org_id=principal.org_id,
        project_id=project_id,
        depth=depth,
        include_weak=include_weak,
    )
