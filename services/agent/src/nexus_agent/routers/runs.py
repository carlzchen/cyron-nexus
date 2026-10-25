"""/internal/agent/projects/{id}/runs, review:complete, rerun-rules. Contract: contracts/internal.yaml."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends

from nexus_agent.service import runs as runs_service
from nexus_common.auth import Principal, internal_principal
from nexus_contracts.generated.internal import RuleRunResult, RunAccepted

router = APIRouter(tags=["agent"])


@router.post(
    "/internal/agent/projects/{project_id}/runs",
    status_code=202,
    response_model=RunAccepted,
)
def start_run(
    project_id: uuid.UUID,
    principal: Annotated[Principal, Depends(internal_principal)],
) -> RunAccepted:
    """operationId agentStartRun."""
    return runs_service.start_run(principal, project_id)


@router.post(
    "/internal/agent/projects/{project_id}/review:complete",
    status_code=202,
    response_model=RunAccepted,
)
def complete_review(
    project_id: uuid.UUID,
    principal: Annotated[Principal, Depends(internal_principal)],
) -> RunAccepted:
    """operationId agentCompleteReview."""
    return runs_service.complete_review(principal, project_id)


@router.post(
    "/internal/agent/projects/{project_id}/rerun-rules",
    response_model=RuleRunResult,
)
def rerun_rules(
    project_id: uuid.UUID,
    principal: Annotated[Principal, Depends(internal_principal)],
) -> RuleRunResult:
    """operationId agentRerunRules."""
    return runs_service.rerun_rules(principal, project_id)


__all__ = ["router"]
