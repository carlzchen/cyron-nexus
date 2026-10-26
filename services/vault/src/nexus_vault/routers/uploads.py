"""``/internal/vault/uploads``. Contract: contracts/internal.yaml."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends

from nexus_common.auth import Principal, internal_principal
from nexus_contracts.generated.internal import UploadBatchRequest, UploadBatchResult
from nexus_vault.service.uploads import create_upload_batch

router = APIRouter(tags=["vault"])


@router.post(
    "/internal/vault/uploads",
    response_model=UploadBatchResult,
    status_code=201,
    operation_id="vaultCreateUploadBatch",
)
def vault_create_upload_batch(
    body: UploadBatchRequest,
    principal: Annotated[Principal, Depends(internal_principal)],
) -> UploadBatchResult:
    """Register a batch of private files the gateway already wrote to ``private-<org_id>``."""
    return create_upload_batch(body, org_id=principal.org_id, actor=principal.actor or "svc:vault")


__all__ = ["router"]
