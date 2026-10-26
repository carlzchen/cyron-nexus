"""GET /internal/registry/quota. Contract: contracts/internal.yaml."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends

from nexus_common.auth import Principal, internal_principal
from nexus_contracts.generated.internal import QuotaReport
from nexus_registry.providers.quota import QuotaLedger

router = APIRouter(tags=["registry"])


def get_quota_ledger() -> QuotaLedger:
    """Dependency seam so tests can supply a Redis-free ledger."""
    return QuotaLedger()


@router.get(
    "/internal/registry/quota",
    response_model=QuotaReport,
    operation_id="registryQuota",
)
def registry_quota(
    principal: Annotated[Principal, Depends(internal_principal)],
    ledger: Annotated[QuotaLedger, Depends(get_quota_ledger)],
) -> QuotaReport:
    """Remaining daily quota for qcc_mcp/akshare/gleif plus the reset time."""
    return QuotaReport(providers=ledger.report(principal.org_id))
