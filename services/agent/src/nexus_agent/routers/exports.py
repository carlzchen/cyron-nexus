"""``POST /internal/agent/projects/{id}/exports`` — contract: contracts/internal.yaml."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends

from nexus_agent.service import exports as exports_service
from nexus_common.auth import Principal, internal_principal
from nexus_contracts.generated.internal import ExportBuildRequest, ExportBuildResult

router = APIRouter(tags=["agent"])


@router.post(
    "/internal/agent/projects/{project_id}/exports",
    status_code=202,
    response_model=ExportBuildResult,
)
def build_export(
    project_id: uuid.UUID,
    body: ExportBuildRequest,
    principal: Annotated[Principal, Depends(internal_principal)],
) -> ExportBuildResult:
    """operationId agentBuildExport."""
    return exports_service.dispatch_export_request(principal, project_id, body)


__all__ = ["router"]
