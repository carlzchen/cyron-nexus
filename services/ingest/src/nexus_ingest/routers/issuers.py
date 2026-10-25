"""/internal/ingest/issuers/*. Contract: contracts/internal.yaml."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path, Query

from nexus_common.auth import Principal, internal_principal
from nexus_contracts.generated.internal import IssuerCandidate, IssuerCandidatePage
from nexus_ingest.service import issuers as issuer_service

# Same pattern as contracts/openapi.yaml#/components/schemas/ProjectCreate.external_ref
# (review board item 40).
EXTERNAL_REF_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"

ExchangeName = Literal["sse", "szse", "bse", "hkex"]

router = APIRouter(tags=["ingest"])


@router.get(
    "/internal/ingest/issuers/search",
    response_model=IssuerCandidatePage,
    operation_id="ingestSearchIssuers",
)
def search_issuers(
    principal: Annotated[Principal, Depends(internal_principal)],
    exchange: Annotated[ExchangeName, Query()],
    q: Annotated[str, Query(min_length=1, max_length=100)],
    page: Annotated[int, Query(ge=1)] = 1,
    size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> IssuerCandidatePage:
    del principal  # authentication only; issuers are public exchange data
    return issuer_service.search_issuers(exchange, q, page, size)


@router.get(
    "/internal/ingest/issuers/{exchange}/{external_ref}",
    response_model=IssuerCandidate,
    operation_id="ingestGetIssuer",
)
def get_issuer(
    principal: Annotated[Principal, Depends(internal_principal)],
    exchange: Annotated[ExchangeName, Path()],
    external_ref: Annotated[str, Path(min_length=1, max_length=64, pattern=EXTERNAL_REF_PATTERN)],
) -> IssuerCandidate:
    del principal  # authentication only
    return issuer_service.get_issuer(exchange, external_ref)
