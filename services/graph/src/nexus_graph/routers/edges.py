"""/internal/graph/edges/{edge_key}. Contract: contracts/internal.yaml."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query

from nexus_common.auth import Principal, internal_principal
from nexus_contracts.generated.internal import EdgeWithFacts
from nexus_graph.service import queries

router = APIRouter(tags=["graph"])


@router.get("/internal/graph/edges/{edge_key}", response_model=EdgeWithFacts)
def get_edge(
    edge_key: Annotated[str, Path(pattern="^[0-9a-f]{64}$")],
    project_id: Annotated[uuid.UUID, Query()],
    principal: Annotated[Principal, Depends(internal_principal)],
) -> EdgeWithFacts:
    return queries.get_edge(
        org_id=principal.org_id,
        project_id=project_id,
        edge_key=edge_key,
    )
