"""/internal/registry/lookup. Contract: contracts/internal.yaml."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends

from nexus_common.auth import Principal, internal_principal
from nexus_contracts.generated.internal import RegistryLookupRequest, RegistryLookupResult
from nexus_registry.service.lookup import lookup

router = APIRouter(tags=["registry"])


@router.post(
    "/internal/registry/lookup",
    response_model=RegistryLookupResult,
    operation_id="registryLookup",
)
def registry_lookup(
    body: RegistryLookupRequest,
    principal: Annotated[Principal, Depends(internal_principal)],
) -> RegistryLookupResult:
    """Run the business-registry data chain for one entity and persist the facts."""
    return lookup(
        entity_id=body.entity_id,
        fact_kinds=[kind.root for kind in body.fact_kinds],
        org_id=principal.org_id,
        actor=principal.actor or "svc:registry",
        project_id=body.project_id,
        skip_providers=[provider.root for provider in body.skip_providers or []],
        force_refresh=bool(body.force_refresh),
    )
