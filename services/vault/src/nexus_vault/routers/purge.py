"""``/internal/vault/purge``. Contract: contracts/internal.yaml."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict

from nexus_common.auth import Principal, internal_principal
from nexus_vault.service.purge import purge_expired_documents

router = APIRouter(tags=["vault"])


class PurgeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    org_id: uuid.UUID | None = None
    dry_run: bool = False


class PurgeResult(BaseModel):
    deleted_documents: int
    freed_bytes: int


@router.post("/internal/vault/purge", response_model=PurgeResult, operation_id="vaultPurgeExpired")
def vault_purge_expired(
    body: PurgeRequest,
    principal: Annotated[Principal, Depends(internal_principal)],
) -> PurgeResult:
    """Delete private originals past their retention date (called by ``make purge`` / host cron)."""
    del principal  # the purge is platform scoped; the gateway enforces platform_admin
    result = purge_expired_documents(org_id=body.org_id, dry_run=body.dry_run)
    return PurgeResult(
        deleted_documents=int(result["deleted_documents"]),
        freed_bytes=int(result["freed_bytes"]),
    )


__all__ = ["PurgeRequest", "PurgeResult", "router"]
