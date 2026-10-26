"""``POST /internal/agent/projects/{project_id}/qa`` (contracts/internal.yaml, operationId agentAnswerQuestion).

The router only validates HTTP input and delegates to ``nexus_agent.service.qa``; registration in the
FastAPI app belongs to T63.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends

from nexus_agent.service import qa as qa_service
from nexus_common.auth import Principal, internal_principal
from nexus_contracts.generated.internal import QaRequest, QaResult

router = APIRouter(tags=["agent"])


@router.post(
    "/internal/agent/projects/{project_id}/qa",
    response_model=QaResult,
)
def answer_question(
    project_id: uuid.UUID,
    request: QaRequest,
    principal: Annotated[Principal, Depends(internal_principal)],
) -> QaResult:
    """operationId agentAnswerQuestion."""
    return qa_service.answer_question(principal, project_id, request)


__all__ = ["router"]
