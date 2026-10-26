"""``POST /internal/agent/templates`` — contract: contracts/internal.yaml (US-11 AC1)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends

from nexus_agent.service import templates as templates_service
from nexus_common.auth import Principal, internal_principal
from nexus_common.errors import NexusError
from nexus_contracts.generated.internal import TemplateValidateRequest, TemplateValidateResult

router = APIRouter(tags=["agent"])


@router.post(
    "/internal/agent/templates",
    status_code=201,
    response_model=TemplateValidateResult,
)
def validate_template(
    body: TemplateValidateRequest,
    principal: Annotated[Principal, Depends(internal_principal)],
) -> TemplateValidateResult:
    """operationId agentValidateTemplate."""
    result = templates_service.validate_template(body, principal=principal)
    if not result.ok:
        raise NexusError(
            "TEMPLATE_INVALID",
            "template placeholders do not match the mapping",
            errors=[error.model_dump() for error in result.errors],
            template_id=str(result.template_id),
            version=result.version,
        )
    return result


__all__ = ["router"]
