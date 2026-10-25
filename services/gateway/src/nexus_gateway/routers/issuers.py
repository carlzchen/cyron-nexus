"""GET /issuers/search. Contract: contracts/openapi.yaml (tags: issuers).

The exchange project list is owned by the ingest service; the gateway only validates M1 support
(sse/szse), forwards the caller's principal and merges the two exchanges when ``exchange`` is omitted.
"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query

from nexus_common.auth import Principal
from nexus_common.errors import NexusError
from nexus_contracts.generated.api import Exchange, IssuerCandidatePage
from nexus_gateway.clients import Internal
from nexus_gateway.deps import gateway_principal, rate_limited, validate_request_id

router = APIRouter(
    tags=["issuers"],
    dependencies=[Depends(validate_request_id), Depends(rate_limited())],
)

ExchangeName = Literal["sse", "szse", "bse", "hkex"]
M1_EXCHANGES: tuple[Literal["sse", "szse"], ...] = ("sse", "szse")


@router.get(
    "/issuers/search",
    response_model=IssuerCandidatePage,
    operation_id="searchIssuers",
)
def search_issuers(
    current: Annotated[Principal, Depends(gateway_principal)],
    q: Annotated[str, Query(min_length=1, max_length=100)],
    exchange: Annotated[ExchangeName | None, Query()] = None,
    page: Annotated[int, Query()] = 1,
    size: Annotated[int, Query()] = 20,
) -> IssuerCandidatePage:
    if exchange is not None and exchange not in M1_EXCHANGES:
        raise NexusError(
            "NOT_IMPLEMENTED",
            f"{exchange} issuer search is not implemented in M1",
        )

    # contracts/openapi.yaml: out-of-range pagination returns an empty page instead of a validation error.
    if page < 1 or size < 1 or size > 100:
        return IssuerCandidatePage(items=[], page=page, size=size, total=0)

    with Internal(current) as internal:
        if exchange is not None:
            return internal.ingest.search_issuers(Exchange(exchange), q, page, size)

        pages = [
            internal.ingest.search_issuers(Exchange(exchange_name), q, page, size)
            for exchange_name in M1_EXCHANGES
        ]

    total = sum(item.total for item in pages)
    items = [candidate for item in pages for candidate in item.items]
    return IssuerCandidatePage(items=items, page=page, size=size, total=total)


__all__ = ["router"]
