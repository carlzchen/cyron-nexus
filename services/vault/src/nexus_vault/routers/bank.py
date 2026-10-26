"""``/internal/vault/bank/imports``. Contract: contracts/internal.yaml."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends

from nexus_common.auth import Principal, internal_principal
from nexus_contracts.generated.internal import (
    BankImportConfirmRequest,
    BankImportRequest,
    BankImportResult,
)
from nexus_vault.service.bank import confirm_bank_import, propose_bank_import

router = APIRouter(tags=["vault"])


@router.post(
    "/internal/vault/bank/imports",
    response_model=BankImportResult,
    status_code=201,
    operation_id="vaultProposeBankImport",
)
def vault_propose_bank_import(
    body: BankImportRequest,
    principal: Annotated[Principal, Depends(internal_principal)],
) -> BankImportResult:
    """Known bank template -> mapping_id; unknown format -> LLM proposal; nothing imported yet."""
    return propose_bank_import(body, org_id=principal.org_id, actor=principal.actor or "svc:vault")


@router.post(
    "/internal/vault/bank/imports/{import_id}/confirm",
    response_model=BankImportResult,
    operation_id="vaultConfirmBankImport",
)
def vault_confirm_bank_import(
    import_id: uuid.UUID,
    body: BankImportConfirmRequest,
    principal: Annotated[Principal, Depends(internal_principal)],
) -> BankImportResult:
    """Import every row of a proposed mapping in one transaction."""
    return confirm_bank_import(
        import_id,
        body,
        org_id=principal.org_id,
        actor=principal.actor or "svc:vault",
        user_id=principal.user_id,
    )


__all__ = ["router"]
